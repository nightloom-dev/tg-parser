"""Mailbox side: new forum topics, read out of a Gmail inbox over IMAP.

Both forums forbid scripted access to the site itself — the rules say so and
robots.txt closes the section feeds and the search — so nothing here touches
them. What they do send is a letter per new topic in a watched category, to an
account subscribed to it, and reading our own mailbox is nobody else's business.

Read-only twice over: the folder is opened with EXAMINE and every fetch uses
BODY.PEEK, so no letter can be flagged, moved or deleted even by accident. The
inbox is still read from a phone while the bot is young.

What the headers can settle is settled here, for free: that the forum itself
signed the letter (auth.py: every other header is its sender's to write), which
forum, whether it is the first post of a topic, a contractor's [For Hire] tag,
our own account.
Everything else is the models' question, exactly as for a Telegram chat — a
first post becomes a Post and goes through the same two stages and the same
dedup. It used to be the other way round, a word list and
straight to the chat, and the chat filled up with every topic the boards had.
Only letters from a watched forum ever reach a model: the rest of the inbox is
stopped by the headers and never leaves this module.

Polling, not IDLE: the forum itself sits on the mail for about ten minutes, so a
60-second loop costs nothing that matters, and `imaplib` has no IDLE — that
would mean another dependency for latency nobody would notice.

It is a registry source like any other — `SOURCES=telegram,mail` switches it on,
supervise() restarts it, /list and /stats name its feeds, and every first post
goes to `sink`. On top of the sink's own claim it keeps a topic ledger that is
never pruned (store.mail_seen): the sink forgets a claim after a week, and a
letter redelivered months later must not become an order again.

LinkedIn job alerts are the second kind of letter, read off the same
connection (on unless `MAIL_LINKEDIN=0`, see linkedin.py): a letter is up to six jobs,
and each role in it becomes a post of its own.
"""

import asyncio
import email
import email.parser
import email.policy
import email.utils
import html
import imaplib
import json
import logging
import os
import re
import ssl
import threading
import time
from collections import Counter
from datetime import UTC
from email.message import EmailMessage
from typing import NamedTuple
from urllib.parse import urlsplit

from ...core import notify, pipeline, registry, store
from ...core.models import Post
from ...core.registry import Sink
from . import auth, linkedin
from . import store as mail_store

log = logging.getLogger(__name__)

NAME = "mail"

# --- mailbox-only settings ---------------------------------------------------
HOST = os.environ.get("MAIL_HOST", "imap.gmail.com")
PORT = int(os.environ.get("MAIL_PORT", "993"))
USER = os.environ.get("MAIL_USER", "")
# An app password, and only ever from the environment.
PASSWORD = os.environ.get("MAIL_PASS", "")
FOLDER = os.environ.get("MAIL_FOLDER", "INBOX")
# The forum sits on a new topic for about ten minutes before mailing it, so
# anything under a minute is spent waiting on the forum, not on us.
POLL = float(os.environ.get("MAIL_POLL", "60"))
TIMEOUT = float(os.environ.get("MAIL_TIMEOUT", "60"))
# Ceiling per cycle, so a backlog cannot turn into one long burst of cards.
BATCH = int(os.environ.get("MAIL_BATCH", "50"))
# Cycles one letter the server will not hand over may hold the queue up before
# it is skipped. Never zero: a letter is worth a few retries, and never
# unbounded: one of them must not stop the feed for good.
RETRIES = max(1, int(os.environ.get("MAIL_RETRIES", "5")))
# Our own forum account: it posts, and its own posts are not orders.
SELF = os.environ.get("MAIL_SELF", "nightloom")
ALERT_AFTER = int(os.environ.get("MAIL_ALERT_AFTER", "3"))
ALERT_EVERY = float(os.environ.get("MAIL_ALERT_EVERY", "1800"))
# LinkedIn job alerts, forwarded into this mailbox from a personal account.
# On by default; MAIL_LINKEDIN=0 leaves them unread, counted as `li_off`.
LINKEDIN = os.environ.get("MAIL_LINKEDIN", "1") != "0"
# How long one role (company + title) stays a repeat. Long enough to cover the
# same role posted city by city, short enough that a role opened again later
# is read again.
LI_ROLE_TTL = max(1, int(os.environ.get("MAIL_LI_ROLE_TTL", str(30 * 86400))))
# The alerts come daily. This long without one is the forwarding in the
# personal Gmail broken, which from here looks exactly like a quiet day.
LI_QUIET = 36 * 3600

# --- what a forum letter looks like ------------------------------------------
# Header names are Discourse's own. Check them against a real letter before
# trusting this block: scripts/mailprobe.py dumps the headers of the last few
# messages in the inbox, read-only, and prints the verdict this module gives
# each one. Lookups are case-insensitive, so only the spelling matters.
H_POST = "X-Discourse-Post-Id"
H_POST_NUMBER = "X-Discourse-Post-Number"
H_TOPIC = "X-Discourse-Topic-Id"
H_CATEGORY = "X-Discourse-Category"
H_SENDER = "X-Discourse-Sender"


class Forum(NamedTuple):
    """One watched section, and everything needed to recognise its mail.

    `key` names the feed inside the platform, exactly as a chat id does for
    Telegram: statistics, /list and the topic ledger are all kept under
    "mail:<key>", so every section is counted apart.
    """

    key: str
    title: str
    list_id: str
    categories: tuple[str, ...]
    subject: re.Pattern[str]
    base: str
    # Whose accounts post there. One sign-up covers every section of a forum,
    # so a handle is "<site>/<name>", and «Блок» on one section holds in all.
    site: str
    # Post.about: where it was posted, and so what a post there usually is,
    # the way a hiring thread's title goes with an HN comment.
    about: str
    # A board for questions, not for hiring: a topic there reaches the models
    # only when it talks money (PAID). Most of it is people after free advice.
    paid_only: bool = False

    @property
    def source(self) -> str:
        return f"{NAME}:{self.key}"


# Subjects as the boards send them: "n8n Community: <title>" and
# "📣 <title> — Make Community". The bracketed "[n8n Community] [Jobs] <title>"
# is Discourse's other format, kept for the day a board switches back.
N8N_SUBJECT = re.compile(
    r"^\s*(?:\[n8n community\]\s*\[[^\]]*\]|n8n community:)\s*(?P<title>.+)", re.IGNORECASE | re.DOTALL
)
MAKE_SUBJECT = re.compile(
    r"^\s*(?:\[make community\]\s*\[[^\]]*\]\s*|(?:📣\s*)?(?=.+?\s[—–-]\s+make community\s*$))"
    r"(?P<title>.+?)(?:\s+[—–-]\s+make community)?\s*$",
    re.IGNORECASE | re.DOTALL,
)

FORUMS = (
    Forum(
        key="n8n",
        title="n8n · Jobs",
        list_id="jobs.community.n8n.io",
        categories=("jobs",),
        subject=N8N_SUBJECT,
        base="https://community.n8n.io",
        site="n8n",
        about="A new topic in the Jobs category of the n8n Community forum,"
              " where people hire for n8n work and offer it.",
    ),
    Forum(
        key="make",
        title="Make · Hire a Pro",
        list_id="hire-help.hire-a-pro.community.make.com",
        categories=("hire a pro/hire help", "hire help"),
        subject=MAKE_SUBJECT,
        base="https://community.make.com",
        site="make",
        about="A new topic in the Hire a Pro / Hire Help category of the Make"
              " Community forum, where people hire for Make work and offer it.",
    ),
    Forum(
        key="n8n-questions",
        title="n8n · Questions",
        list_id="questions.community.n8n.io",
        categories=("questions",),
        subject=N8N_SUBJECT,
        base="https://community.n8n.io",
        site="n8n",
        about="A new topic in the Questions category of the n8n Community forum,"
              " where people ask how to do things in n8n and mostly want free advice."
              " A word in it looked like money; it is an order only if the author"
              " offers to pay someone to build it.",
        paid_only=True,
    ),
    Forum(
        key="n8n-build",
        title="n8n · Help me Build my Workflow",
        list_id="help-me-build-my-workflow.community.n8n.io",
        categories=("help me build my workflow",),
        subject=N8N_SUBJECT,
        base="https://community.n8n.io",
        site="n8n",
        about="A new topic in the Help me Build my Workflow category of the n8n"
              " Community forum, where people ask for help with a workflow and"
              " mostly want free advice. A word in it looked like money; it is an"
              " order only if the author offers to pay someone to build it.",
        paid_only=True,
    ),
)

# Whose DKIM signature vouches for a forum's mail (auth.signed_by), as
# "<site>:<domain>" pairs, a site named as often as it has domains: the domain
# itself or one under it. Every other header is the sender's to write, List-Id
# included. Both forums are hosted Discourse, which may sign as its host's mail
# domain rather than the forum's, so this is a setting and not code: a topic
# letter it does not cover is `unsigned`, never queued, and the admins hear of
# it once a day with the domains Gmail did see (_unsigned_alert). Never a mail
# provider's own domain, whose signature anyone with an account there gets too;
# and a domain the forum's host is not under vouches only with more (_vouched).
FORUM_DKIM = os.environ.get("MAIL_FORUM_DKIM", "n8n:n8n.io,make:make.com")


def _forum_dkim(value: str) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    """MAIL_FORUM_DKIM read: the domains per site, and every entry that is not
    a watched site and a domain with a dot in it, for validate() to name."""
    sites = {forum.site for forum in FORUMS}
    signers: dict[str, tuple[str, ...]] = {}
    bad: list[str] = []
    for entry in filter(None, (part.strip() for part in value.split(","))):
        site, _, domain = (half.strip() for half in entry.lower().partition(":"))
        # A dot, or "com" alone would let any .com vouch for a forum.
        if site not in sites or not auth.DOMAIN.fullmatch(domain) or "." not in domain:
            bad.append(entry)
        elif domain not in signers.get(site, ()):
            signers[site] = (*signers.get(site, ()), domain)
    return signers, bad


SIGNERS, _SIGNERS_BAD = _forum_dkim(FORUM_DKIM)

# What makes a question a request for paid work: an offer to pay, a budget or
# a sum, a hire. Only opens the door for a paid_only board's topic: the models
# still judge it like any other post, and its `about` tells them the word may
# be a false alarm ("token budget", "a new hire in BambooHR"). A paid plan, a
# payment workflow, a rate limit, `$json` and `$1` are not in it. Searched over
# text with its whitespace folded to single spaces (paid_text), hence the
# literal spaces. Every digit run is bounded: a forum post is untrusted input,
# and `[\d,.]*` after `\b` backtracks quadratically over a long "1,2,3,...".
# ponytail: an English word list, blind to an order that never says money.
# Widen it from the `unpaid` rows in the journal when one turns up there.
PAID = re.compile(
    r"\b(?:will(?:ing)?|happy|ready|able|open|can|could|would) (?:to )?pay(?:ing)?\b"
    r"|['’](?:ll|d) pay\b|\bpaying (?:for|someone|somebody|you)\b"
    r"|\bpay (?:someone|somebody|you|a (?:dev|developer|freelancer|consultant|expert|pro))\b"
    r"|\bpaid (?:help|support|gig|job|work|project|task|engagement|request|opportunity"
    r"|service|role|position|consult\w*)\b"
    r"|\bbudget\b|\bcompensat\w*|\bbount(?:y|ies)\b|\bfreelanc\w*|\bcontractors?\b|\bhir(?:e|ing)\b"
    # $150, $1,500, €1.500, $5k, $1.5k — and not $1, a regex group.
    r"|[$€£] ?(?:\d{2,}|\d{1,3}(?:[.,]\d{3})+|\d{1,6}(?:[.,]\d{1,2})?k\b)"
    # 50 USD, 2k EUR, 100$, 1.500 € — and not "5 $json".
    r"|\b\d[\d,.]{0,15} ?k? ?(?:(?:usd|eur|gbp|dollars?|euros?|bucks)\b|[$€£](?!\w))"
    r"|\b(?:usd|eur|gbp) ?\d",
    re.IGNORECASE,
)


# Contractors advertising themselves, not clients with work. The tag is the
# forums' own convention; the bare forms catch the ones who skip it.
SELF_PROMO = re.compile(r"\[for hire\]|\[offer\]|\bfor hire\b|\bhire me\b", re.IGNORECASE)

# Leading "[n8n Community] [Jobs]" and friends, for a subject that does not match
# the shape we expect.
_TAGS = re.compile(r"^(?:\s*\[[^\]]*\])+")
# Where the forum's own signature starts. Everything below it is the same three
# lines on every letter, and they are the same noise to a model as to a person.
# A post and a letter are untrusted text, so every pattern that cleans one is
# linear in it, here and below: `[ \t]*` and not `\s*` after `^`, which ran on
# through every blank line below each line start, quadratic in a run of them.
_FOOTER = (
    re.compile(r"^[ \t]*\[?Visit Topic\]?", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^[ \t]*To respond,? reply to this email", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^[ \t]*To unsubscribe from these emails", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^[ \t]*Previous Replies[ \t]*$", re.MULTILINE | re.IGNORECASE),
)
# Only for the HTML fallback in body_text: Discourse mail is plain enough that
# dropping the tags leaves readable text. A script or a style is found by its
# opening and then its end, as boards/feeds.py does, not by
# `<(script|style)\b.*?</\1>`, which rescanned the rest of the text from every
# one left open; and a tag is `[^<>]`, so a bare "<" ends at the next one
# instead of scanning to the end of the text.
_CODE = re.compile(r"<(script|style)\b", re.IGNORECASE)
_CODE_END = {"script": re.compile(r"</script\s*>", re.IGNORECASE),
             "style": re.compile(r"</style\s*>", re.IGNORECASE)}
_TAGS_HTML = re.compile(r"<[^<>]*>")
_URL = re.compile(r"https?://[^\s<>\]]+")
# The most of a letter's text that is read, in characters. A forum post is a
# few KB and a LinkedIn digest about ten, and the stages read the first few
# thousand characters of a post; past this it is no post, and every step that
# cleans it costs in proportion to it.
BODY_MAX = 64 * 1024


# --- reading one letter ------------------------------------------------------

def _get(msg: EmailMessage, name: str) -> str:
    """One header as flat text. Missing, folded and RFC 2047-encoded headers all
    come back as a plain string."""
    value = msg.get(name)
    if value is None:
        return ""
    try:
        return " ".join(str(value).split())
    except (LookupError, UnicodeError, ValueError):
        # An unknown charset or a mangled encoded word: not something to filter
        # on, and not a reason to drop the whole letter either.
        log.warning("undecodable header %s", name)
        return ""


def forum_of(msg: EmailMessage) -> Forum | None:
    """Which watched section this letter belongs to, if any."""
    list_id = _get(msg, "List-ID").lower()
    for forum in FORUMS:
        if forum.list_id in list_id:
            return forum
    # Fallback: the same fact stated by another header, for the day a forum
    # changes how it builds List-ID. A category name is only a forum's own
    # with that forum's host beside it: a name like "Questions" fits any board.
    category = _get(msg, H_CATEGORY).strip().lower()
    where = f"{_get(msg, 'Message-Id')} {_get(msg, 'List-Archive')}".lower()
    for forum in FORUMS:
        if category and category in forum.categories and urlsplit(forum.base).netloc in where:
            return forum
    return None


def _own(forum: Forum, domain: str) -> bool:
    """Whether a signing domain is the forum's own: its host is that domain
    or under it (community.n8n.io, n8n.io)."""
    host = urlsplit(forum.base).netloc
    return host == domain or host.endswith("." + domain)


# A Message-Id as Discourse writes it, one id in brackets: what is after its
# "@" is the host of the forum that wrote it.
_MESSAGE_ID = re.compile(r"<[^<>@\s]+@([^<>@\s]+)>")


def _vouched(msg: EmailMessage, forum: Forum) -> bool:
    """Whether a signature MAIL_FORUM_DKIM accepts for the forum is on the
    letter, and enough to believe it is the forum's.

    The forum's own domain is enough alone. Any other is a hosting's or a mail
    service's, and every other forum there signs with it too: a neighbour at
    community.n8n.io.evil.example names jobs.community.n8n.io in its List-Id
    and passed for the n8n board. Signed by one of those, the letter counts
    only with a single Message-Id on the forum's own host, which the hosting's
    software writes from the forum's address and a neighbour's cannot.
    """
    domains = SIGNERS.get(forum.site, ())
    own = [domain for domain in domains if _own(forum, domain)]
    if auth.signed_by(msg, *own):
        return True
    others = [domain for domain in domains if domain not in own]
    if not others or not auth.signed_by(msg, *others):
        return False
    try:
        ids = msg.get_all("Message-Id") or []
        home = _MESSAGE_ID.fullmatch(" ".join(str(ids[0]).split())) if len(ids) == 1 else None
    except (LookupError, UnicodeError, ValueError):
        return False
    return home is not None and home[1].lower() == urlsplit(forum.base).netloc


def first_post(msg: EmailMessage) -> str:
    """Empty when this is the first post of a topic, otherwise why it is not.

    A post notification carries a post id; digests, forum admin mail and
    anything else in the inbox do not. Replies carry In-Reply-To — that is the
    whole difference — and when the forum also stamps a post number, 1 says the
    same thing a second time.
    """
    if not _get(msg, H_POST):
        return "not_a_post"
    if _get(msg, "In-Reply-To") or _get(msg, H_POST_NUMBER) not in ("", "1"):
        return "reply"
    return ""


def title_of(subject: str, forum: Forum) -> str:
    """The topic's own title, out of 'n8n Community: <title>' and the like.

    A subject that does not match that shape is still delivered: the headers
    have already said what the letter is, and a forum changing its subject
    format must not quietly cost us orders. It is logged, because that is the
    line to fix when it happens.
    """
    if m := forum.subject.match(subject):
        return m.group("title").strip()
    if subject:
        log.info("unexpected subject from %s: %r", forum.title, subject[:120])
    return _TAGS.sub("", subject).strip() or subject.strip()


def body_text(msg: EmailMessage) -> str:
    """The post as the forum wrote it — markdown, in the text/plain part.

    Discourse sends multipart/alternative, so the plain part is always there.
    An HTML-only letter still has to produce something: an empty card would be
    a title and a link, and nothing to read the label off.
    """
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        log.warning("letter with no readable body part")
        return ""
    try:
        text = str(part.get_content())
    except (LookupError, UnicodeError, KeyError):
        # Unknown or mislabelled charset: take the bytes and salvage what decodes.
        text = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
    if len(text) > BODY_MAX:
        log.warning("letter text of %d characters, only the first %d read", len(text), BODY_MAX)
        text = text[:BODY_MAX]
    if part.get_content_type() == "text/html":
        log.warning("no text/plain part, falling back to the HTML one")
        text = html.unescape(_TAGS_HTML.sub(" ", _drop_code(text)))
        # A paragraph a line and a blank line between, out of whatever the
        # markup's breaks left. By the line: a pattern that starts with a run
        # of spaces is tried from each of them, quadratic in a long one.
        lines = [line.strip() for line in text.split("\n")]
        text = "\n".join(line for at, line in enumerate(lines) if line or (at and lines[at - 1]))
    return text


def _drop_code(markup: str) -> str:
    """The markup without its scripts and styles."""
    out, pos = [], 0
    while opened := _CODE.search(markup, pos):
        out.append(markup[pos:opened.start()])
        closed = _CODE_END[opened.group(1).lower()].search(markup, opened.end())
        if closed is None:
            # Never closed: the rest of it is the script.
            return " ".join(out)
        pos = closed.end()
    out.append(markup[pos:])
    return " ".join(out)


def _is_rule(line: str) -> bool:
    line = line.strip()
    return len(line) >= 3 and not line.strip("-")


def strip_footer(text: str) -> str:
    """Drop the forum's signature block, which is identical on every letter,
    and the rules of dashes left above it."""
    cut = len(text)
    for mark in _FOOTER:
        if m := mark.search(text):
            cut = min(cut, m.start())
    # By the line, not `(?:\n\s*-{3,})+\Z`: that was tried again from every
    # line of a long run of rules that did not end the text.
    lines = text[:cut].rstrip().split("\n")
    while len(lines) > 1 and _is_rule(lines[-1]):
        lines.pop()
        while len(lines) > 1 and not lines[-1].strip():
            lines.pop()
    return "\n".join(lines).rstrip()


def paid_text(subject: str, msg: EmailMessage) -> str:
    """What PAID is searched over: the subject and the post, each run of
    whitespace — a line break, a double space, an &nbsp; — one space."""
    return " ".join(f"{subject}\n{strip_footer(body_text(msg))}".split())


def link_of(msg: EmailMessage, forum: Forum, topic_id: str) -> str:
    """The topic's own page. List-Archive carries it, but only a link on the
    forum's own site is taken from there: the header is the sender's to write,
    and the link is the card's main button. /t/<id> is what Discourse itself
    redirects from, so it works when the header is missing or points
    elsewhere. The board itself when neither is there: an order card always
    has a source to open."""
    if m := _URL.search(_get(msg, "List-Archive")):
        try:
            if urlsplit(m.group(0)).netloc.lower() == urlsplit(forum.base).netloc:
                return m.group(0)
        except ValueError:
            pass
        log.warning("%s: List-Archive is not on %s, the link is built instead",
                    forum.title, forum.base)
    return f"{forum.base}/t/{topic_id}" if topic_id.isdigit() else forum.base


def topic_key(post: Post) -> str:
    """The key in the topic ledger. Topic ids are per forum and the boards are
    in the same low range, so the key names the feed too — otherwise one
    board's topic 4120 would suppress the other's forever."""
    return f"{post.source}:{post.external_id}"


# What each verdict means to the operator reading /mail. Only letters from a
# watched forum are journalled, so `foreign` and `unparsable` never show up.
VERDICT_LABELS = {
    "ok": "новая тема, передана в разбор",
    "not_a_post": "дайджест или служебное письмо",
    "reply": "ответ в уже известной теме",
    "self_promo": "исполнитель рекламирует себя",
    "ours": "наш собственный пост",
    "no_topic": "письмо без id темы",
    "unpaid": "вопрос без упоминания оплаты",
    "unsigned": "письмо форума без подписи форума, не принято",
    "li_unsigned": "LinkedIn без подписи DKIM, не принято",
    "li_template": "незнакомое письмо LinkedIn без вакансий",
    "li_empty": "алерт LinkedIn без вакансий: формат поменялся?",
    "li_block": "часть вакансий LinkedIn не прочитана",
}

# What examine() says a letter belongs to: a forum, or a LinkedIn alert. Both
# have `.source` and `.title`, which is all the loop needs of either.
Feed = Forum | linkedin.Alert


def examine(raw: bytes) -> tuple[str, Feed | None, list[Post]]:
    """What to do with one letter: (verdict, feed, posts).

    A LinkedIn alert first, by its From — cheap, and its verdicts are
    linkedin.parse's, or `li_off` when reading them is switched off. Then the
    forums, whose verdicts are, in the order they are decided: `foreign` (not
    one of the watched lists), `not_a_post` (a digest or forum admin mail),
    `reply` (a post inside an existing topic), `self_promo` (a contractor
    advertising), `ours` (our own account), `unsigned` (a new topic but for
    the signature: none MAIL_FORUM_DKIM accepts for that forum is on it, or
    one that is not the forum's own without the forum's Message-Id (_vouched),
    so none of its headers is believed), `unpaid` (a question board's topic
    that never mentions pay), `no_topic` (nothing to deduplicate on) and `ok`,
    the only one that carries
    posts: the first post of a topic, or a post per role in a LinkedIn letter,
    as the pipeline will read them.
    """
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception:
        log.exception("unparsable letter")
        return "unparsable", None, []

    if linkedin.is_alert(msg):
        if not LINKEDIN:
            # Not read, and not a stranger either: counted apart, or a day of
            # alerts would pass for new mail from somewhere nobody watches.
            return "li_off", None, []
        if not linkedin.signed(msg):
            # Before the body is read: a From is anyone's to write, and the
            # body is where a hostile letter spends the time. Its alert id and
            # its numbers are not believed either, so it counts under SOURCE.
            log.warning("LinkedIn letter (%s) without LinkedIn's signature, not read",
                        _get(msg, "X-LinkedIn-Template"))
            return "li_unsigned", linkedin.Alert(""), []
        verdict, alert, jobs = linkedin.parse(msg, body_text(msg))
        if verdict != "ok":
            return verdict, alert, []
        return verdict, alert, linkedin.posts(alert, jobs, _sent_at(msg))

    forum = forum_of(msg)
    if forum is None:
        return "foreign", None, []
    if reason := first_post(msg):
        return reason, forum, []

    subject = _get(msg, "Subject")
    if SELF_PROMO.search(subject):
        return "self_promo", forum, []
    sender = _get(msg, H_SENDER)
    # `sender and` is not redundant: with MAIL_SELF left empty, comparing two
    # empty strings would call every letter our own and drop the lot.
    if sender and sender.strip().lower() == SELF.strip().lower():
        return "ours", forum, []
    if not _vouched(msg, forum):
        # Before the body is read or anything is taken off it as fact: what it
        # says it is, its topic id and its link are all its sender's words.
        # Queued, it would put a link of theirs on every matching card, and
        # claim a topic id that the real topic would then be a repeat of, for
        # good. After the header checks above, which only ever turn a letter
        # away, so this verdict is a topic lost to its signature alone, which
        # is what _unsigned_alert tells the admins of.
        log.warning("letter for %s without the forum's signature, not read", forum.title)
        return "unsigned", forum, []
    if forum.paid_only and not PAID.search(paid_text(subject, msg)):
        return "unpaid", forum, []

    # Message-Id as a fallback key: without something stable to remember, a
    # re-delivered letter would be read twice.
    topic_id = _get(msg, H_TOPIC) or _get(msg, "Message-Id")
    if not topic_id:
        return "no_topic", forum, []
    return "ok", forum, [_post(msg, forum, subject, sender, topic_id)]


def _sent_at(msg: EmailMessage) -> int:
    """The letter's Date, which is what stage 3 judges freshness by and
    /status measures the lag from. 0 when the letter does not say."""
    try:
        sent = email.utils.parsedate_to_datetime(_get(msg, "Date"))
        # "-0000" parses without a zone, which .timestamp() would read as the
        # server's local time. RFC 5322 means UTC by it.
        return int((sent if sent.tzinfo else sent.replace(tzinfo=UTC)).timestamp())
    except (TypeError, ValueError, IndexError, OverflowError):
        return 0


def _post(msg: EmailMessage, forum: Forum, subject: str, sender: str, topic_id: str) -> Post:
    """The first post of a topic, as the pipeline will read it."""
    title = title_of(subject, forum)
    return Post(
        source=forum.source,
        external_id=topic_id,
        # The title first: on a job board it is half the order ("n8n expert for
        # a HubSpot sync"), and the post under it rarely says it again. Then the
        # whole post, not an excerpt — job posts put the stack in a requirements
        # block at the bottom, and the stages cut to their own windows anyway.
        text=f"{title}\n\n{strip_footer(body_text(msg))}".strip(),
        url=link_of(msg, forum, _get(msg, H_TOPIC)),
        # The forum handle: the card's "who", and the client key dedup groups
        # reposts by. Written to on the forum, not in Telegram.
        author=sender or None,
        # The handle is the forum's own, so the forum goes with it: the same
        # name on the n8n and the Make boards is two accounts, maybe two people.
        # Its site, not its section: one n8n account posts in all three.
        author_id=f"{forum.site}/{sender.strip().lower()}" if sender.strip() else None,
        # When the forum mailed it.
        created_at=_sent_at(msg),
        about=forum.about,
        # For /mail and the log. Nothing in core reads it.
        raw={"title": title},
    )


# --- IMAP --------------------------------------------------------------------
# imaplib is blocking and not thread-safe, so every call below runs inside
# asyncio.to_thread and poll_loop is the only caller — one cycle at a time,
# never two threads in the same connection. A cancelled cycle — /off, the
# process stopping — leaves its thread running to the end of its request, so
# _IMAP is held for the whole of one, and the cycle after /on waits for it.

_conn: imaplib.IMAP4_SSL | None = None
_validity = 0
# The most of one letter that is fetched, in bytes. A forum letter or a
# LinkedIn alert is tens of KB, and anything in the folder is fetched; a
# letter with attachments is megabytes, and a batch of fifty of them, held
# whole before the first was read, was a gigabyte. The headers and the text
# come first, so this much of a letter is all that is ever read of it anyway.
LETTER_MAX = 1024 * 1024
_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")
# Reentrant: _fetch_new closes a connection that went away while it holds it.
_IMAP = threading.RLock()


def _connect() -> imaplib.IMAP4_SSL:
    global _validity
    # A context of our own, or none of the certificate is checked: imaplib's
    # default is the unverified one (PEP 476 changed only HTTPS), and LOGIN
    # hands the app password to whoever answers on HOST:PORT.
    conn = imaplib.IMAP4_SSL(HOST, PORT, ssl_context=ssl.create_default_context(),
                             timeout=TIMEOUT)
    conn.login(USER, PASSWORD)
    # EXAMINE rather than SELECT: the server itself refuses every flag change on
    # this session, so no letter here can be marked read.
    typ, _ = conn.select(FOLDER, readonly=True)
    if typ != "OK":
        raise imaplib.IMAP4.error(f"cannot open {FOLDER}: {typ}")
    # response() returns (code, data) — the code, never "OK" — so there is no
    # status to check here. Getting this wrong left _validity at 0 forever, and
    # with it the re-baseline that a rebuilt mailbox depends on.
    _, dat = conn.response("UIDVALIDITY")
    try:
        # Absent is not the same as changed: re-baselining on a header we could
        # not read would throw away every letter waiting in the folder. EXAMINE
        # is required to carry it, so failing here is the honest answer.
        _validity = int(dat[0])
    except (IndexError, TypeError, ValueError) as exc:
        raise imaplib.IMAP4.error(f"no usable UIDVALIDITY for {FOLDER}") from exc
    log.info("mailbox open: %s uidvalidity=%s", FOLDER, _validity)
    return conn


def _close() -> None:
    """Drop the connection. Never CLOSE — that is the command that expunges."""
    global _conn
    with _IMAP:
        conn, _conn = _conn, None
        if conn is None:
            return
        try:
            conn.logout()
        except (OSError, imaplib.IMAP4.error):
            pass


def _ensure() -> imaplib.IMAP4_SSL:
    global _conn
    if _conn is not None:
        try:
            if _conn.noop()[0] == "OK":
                return _conn
        except (OSError, imaplib.IMAP4.error):
            pass
        log.info("mailbox connection went away, reconnecting")
        _close()
    _conn = _connect()
    return _conn


def _uids(conn: imaplib.IMAP4_SSL, *criteria: str) -> list[int]:
    typ, dat = conn.uid("SEARCH", None, *criteria)
    if typ != "OK" or not dat or not dat[0]:
        return []
    return sorted(int(x) for x in dat[0].split())


def _newest_uid(conn: imaplib.IMAP4_SSL) -> int:
    """Highest uid in the folder. '*:*' is the cheap way to ask for it."""
    uids = _uids(conn, "UID", "*:*")
    return uids[-1] if uids else 0


def _fetch(conn: imaplib.IMAP4_SSL, uid: int) -> bytes | None:
    """One letter, up to LETTER_MAX of it. PEEK, so the server does not set
    \\Seen.

    Headers first and the body only for survivors would save a round trip, but
    this mailbox sees a few dozen letters a day and the branch costs more than
    the bytes do. A partial fetch costs no round trip at all, and the size
    asked for beside it says whether the letter was cut.
    """
    typ, dat = conn.uid("FETCH", str(uid), f"(RFC822.SIZE BODY.PEEK[]<0.{LETTER_MAX}>)")
    if typ != "OK":
        # Transient as far as we can tell. Raising stops the batch here, so the
        # cursor cannot move past a letter nobody has read.
        raise imaplib.IMAP4.error(f"fetch of uid {uid} answered {typ}")
    for part in dat:
        if isinstance(part, tuple) and len(part) > 1 and part[1]:
            raw = bytes(part[1])
            # The size may come before the letter or after it, as the server
            # pleases: it is looked for in everything but the letter itself.
            meta = b" ".join(p[0] if isinstance(p, tuple) else p for p in dat if p)
            if (size := _SIZE.search(meta)) and int(size[1]) > len(raw):
                log.warning("uid %s is %s bytes, only the first %d read", uid, size[1], len(raw))
                _cut.add(uid)
            return raw
    # OK, and nothing in it: the letter is gone from the folder, which is what
    # it looks like when someone clears the inbox from their phone mid-cycle.
    log.info("uid %s is no longer in the folder", uid)
    return None


def _fetch_new(known_validity: int, last_uid: int) -> tuple[int, int, list[tuple[int, bytes]]]:
    """Blocking half of one cycle: (uidvalidity, baseline uid, letters)."""
    with _IMAP:
        return _read_new(known_validity, last_uid)


def _read_new(known_validity: int, last_uid: int) -> tuple[int, int, list[tuple[int, bytes]]]:
    conn = _ensure()
    if last_uid < 0 or _validity != known_validity:
        # First run, or the mailbox was rebuilt and uids restarted from 1.
        # Either way, start at the newest letter: replaying an inbox as alerts
        # would be a hundred notifications nobody asked for.
        newest = _newest_uid(conn)
        # The uids are about to mean something else, and so are the counts.
        _retries.clear()
        _cut.clear()
        log.info("mailbox baseline set at uid %s (uidvalidity %s)", newest, _validity)
        return _validity, newest, []

    # "n:*" is a range, not a lower bound: when the newest uid is below n the
    # server still answers with that one message, so filter it out again here.
    fresh = [u for u in _uids(conn, f"UID {last_uid + 1}:*") if u > last_uid][: BATCH]
    letters = []
    for uid in fresh:
        try:
            raw = _fetch(conn, uid)
        except imaplib.IMAP4.error:
            if _attempts_left(_retries, uid, RETRIES):
                raise
            # Refused this many cycles running: whatever it is, it is not
            # transient, and one letter must not hold up every letter behind it.
            log.error("giving up on uid %s after %d attempts", uid, RETRIES)
            _retries.pop(uid, None)
            continue
        _retries.pop(uid, None)
        if raw is not None:
            letters.append((uid, raw))
    return _validity, last_uid, letters


# Consecutive failed fetches per uid. A letter the server will not hand over
# must not hold up the letters behind it forever, and which failures are
# permanent is not something a list of exception classes can be trusted to
# know — so the count is simply bounded.
_retries: dict[int, int] = {}
# Letters a fetch cut at LETTER_MAX, for the cycle to count: the fetch runs in
# a thread, and the database is the loop's. Counted when the cursor moves past
# one, which it does once: a cycle that fails after the fetch reads the letter
# again, and counting each read counted one letter once a failed cycle.
_cut: set[int] = set()


def _attempts_left(counter: dict, key, limit: int) -> bool:
    """Count this attempt, and say whether the next one is worth making."""
    counter[key] = counter.get(key, 0) + 1
    return counter[key] < limit


def _cursor() -> int:
    """Where the last cycle stopped, or -1 when nothing has been read yet. An
    empty inbox baselines at 0, so a missing row and uid 0 have to differ —
    otherwise the first letter to ever arrive is taken as a baseline instead of
    being delivered."""
    stored = mail_store.state("last_uid")
    return int(stored) if stored is not None else -1


# --- the loop ----------------------------------------------------------------

async def _handle(raw: bytes, uid: int, sink: Sink) -> str:
    """What one letter turned out to be.

    The verdict is returned rather than logged here: a busy inbox is dozens of
    letters a cycle, and the useful line is the breakdown of a whole batch.
    """
    global _last_letter, _last_lag
    _last_letter = time.time()
    store.bump_platform(NAME, "letters")
    # In a thread: however long one letter takes to read, the bot, the outbox
    # and every other source go on meanwhile. examine() touches no database.
    verdict, feed, posts = await asyncio.to_thread(examine, raw)
    if feed is None:
        # Everything else in the inbox: password resets, digests, people writing
        # to the address. Not counted against a forum, because it is not theirs
        # — but counted, because a forum that changed its List-Id lands here and
        # would otherwise vanish from every report without a trace. LinkedIn
        # with reading switched off is known mail, and kept out of that count.
        store.bump_platform(NAME, "li_off" if verdict == "li_off" else "foreign")
        return verdict
    alert = feed if isinstance(feed, linkedin.Alert) else None
    if alert is not None:
        # Before anything else: an alert is a feed from its first letter on.
        mail_store.touch_feed(alert.source, alert.title, rename=bool(alert.query))
        if verdict == "ok":
            # Only a letter that was read: a day of letters refused for their
            # signature or their shape is as quiet, for orders, as no letters.
            mail_store.set_state(LI_LAST, str(store.now()))
    # The journal is written before anything can fail below, so a letter that
    # breaks the cycle still shows up in /mail — that is precisely the one the
    # operator is looking for. Titles are only known for `ok`: every other
    # verdict is decided before examine() gets that far.
    first = posts[0] if posts else None
    subject = first.raw["title"] if first else ""
    if alert is not None and first:
        subject = f"{alert.shown}{f' из {alert.new}' if alert.new else ''}: {subject}"
    mail_store.log_letter(
        feed.title, verdict, uid, subject=subject,
        sender=first.author if first else None,
        topic_id=first.external_id if first else None,
    )
    # Every letter of the feed's, whatever it turns out to be. Not `seen`: the
    # sink counts that one, for what reached the models, the same as for every
    # other feed — so the gap between the two is what the headers stopped.
    # Counted per read, not per letter: a cycle that fails part-way is read
    # again. Bounded by MAIL_RETRIES, and the alternative — counting only what
    # survives — would hide the letters that never do.
    store.bump(feed.source, "letters")
    if alert is not None and alert.shown:
        # The job blocks in the letter, before roles are merged: `seen` next to
        # it is what was left to read.
        store.bump(feed.source, "jobs", alert.shown)
    if alert is not None and alert.dropped:
        # Blocks that are jobs and could not be read: lost, so said out loud.
        # A letter with nothing else in it is journalled for its verdict below.
        store.bump(feed.source, "rej:li_block", alert.dropped)
        if posts:
            await _journal(raw, uid, feed, "li_block")
    if not posts:
        # Every verdict, not only self_promo: "forty letters, two orders" is a
        # question /stats can only answer if it can say the other thirty-eight
        # were replies. `self_promo` lands in the same bucket a freelancer
        # advertising in a Telegram chat does.
        store.bump(feed.source, f"rej:{verdict}")
        if verdict in JOURNALLED:
            await _journal(raw, uid, feed, verdict)
        if verdict == "unsigned" and isinstance(feed, Forum):
            await _unsigned_alert(feed, raw)
        return verdict
    queued = 0
    for post in posts:
        # A LinkedIn role is a repeat for a while, a forum topic for good.
        key = linkedin.role_key(post) if alert is not None else topic_key(post)
        if not mail_store.unseen(key, LI_ROLE_TTL if alert is not None else None):
            store.bump(feed.source, "dupes")
            if alert is not None:
                # Unlike a topic, a role is a guess about two jobs being one,
                # and the journal is where a wrong guess can be found.
                pipeline.skipped(post, "li_repeat", key)
            continue
        # Claimed after the queue took it, not before (see mail_store.unseen).
        # A sink that raises leaves nothing claimed for this post, and the
        # next read of the letter tries it again; the posts before it in the
        # same letter are claimed, and are dupes then.
        fresh = await sink(post)
        if alert is not None:
            mail_store.claim_role(key, LI_ROLE_TTL)
        else:
            mail_store.claim_topic(key)
        if not fresh:
            # Claimed by the sink but not by the ledger: the second read of a
            # letter whose first read failed after the queue already had it.
            store.bump(feed.source, "dupes")
            continue
        queued += 1
        if post.created_at:
            _last_lag = time.time() - post.created_at
        log.info("new %s %s · %s", "role" if alert else "topic", key, post.raw["title"][:80])
    return "queued" if queued else "dupe"


# The verdicts that are a judgement about a first post, and so could be wrong
# about an order: a subject that only reads like a contractor's, a question
# that pays in words PAID does not know, a topic without the header that names
# it. Their whole text goes to the journal, so a client the word list took for
# a freelancer, or for someone after free advice, can be found. Replies, digests and
# our own posts are what the headers settle beyond doubt. A LinkedIn letter
# that was not read — unsigned, an unknown kind, or no jobs where there should
# be some — is the same: the one to find by eye when the format changes. So is
# a forum letter without the forum's signature: forged, or the forum signing
# differently, and only the second is worth a look.
JOURNALLED = frozenset({"self_promo", "unpaid", "no_topic", "unsigned",
                        "li_unsigned", "li_template", "li_empty"})
# mail_state keys: when the last LinkedIn letter was read, and when reading
# them was switched on — the silence is counted from the later of the two.
LI_LAST, LI_SINCE = "li_last", "li_since"


# How many different signatures the unsigned tally tells apart before the
# rest are counted together, and what the two labels that are no domain say.
UNSIGNED_KINDS = 8
_NO_LABEL = {"": "подписи нет", "*": "другие подписи"}


async def _unsigned_alert(forum: Forum, raw: bytes) -> None:
    """A topic turned away for its signature alone, told to the admins.

    From here a forgery and a forum signing as a domain MAIL_FORUM_DKIM does
    not name look the same, and the second is every topic of that forum lost,
    with only a counter to show for it. So the letters are tallied per forum
    site by what Gmail saw sign them, and the first one of a day sends the
    tally since the last alert: once a day per forum, never per letter. The
    alert names the domains but never offers one as the fix, since a forger
    can sign as a domain of their own just as well.
    """
    domains = await asyncio.to_thread(_signers_of, raw)
    key = f"unsigned:{forum.site}"
    today = store.day()
    try:
        tally = json.loads(mail_store.state(key) or "{}")
        seen: dict[str, int] = tally["seen"]
    except (ValueError, KeyError, TypeError):
        tally, seen = {"since": today}, {}
    # Bounded both ways: the signatures on a letter are its sender's to add,
    # and so is a new domain on every letter.
    label = ", ".join(domains[:3]) + (", ..." if len(domains) > 3 else "")
    if label not in seen and len(seen) >= UNSIGNED_KINDS:
        label = "*"
    seen[label] = seen.get(label, 0) + 1
    if tally.get("alerted") == today:
        mail_store.set_state(key, json.dumps({**tally, "seen": seen}))
        return
    # Saved before the alert is sent, so a letter read again after a failure
    # further on does not send it twice. One that reaches no admin is kept
    # (_owed) and sent again with the next cycle, not with tomorrow's letter.
    mail_store.set_state(key, json.dumps({"since": today, "alerted": today, "seen": {}}))
    shown = "\n".join(
        f"• {html.escape(label) if label not in ('', '*') else _NO_LABEL[label]}: {count}"
        for label, count in sorted(seen.items(), key=lambda item: -item[1])
    )
    accepted = ", ".join(SIGNERS.get(forum.site, ())) or "ни одного"
    host = urlsplit(forum.base).netloc
    labels = host.split(".")
    owns = ", ".join(".".join(labels[at:]) for at in range(len(labels) - 1))
    host = html.escape(host)
    # Never "add the hosting's domain": every forum on a hosting signs with
    # it, and added, it let any of them post as this one (_vouched).
    await _owed.tell(
        f"⚠️ <b>Почта: темы форума {html.escape(forum.site)} не приняты</b> - подпись DKIM"
        f" на письмах не подтверждает, что они с форума (MAIL_FORUM_DKIM: {html.escape(accepted)}).\n"
        f"Отклонено с {html.escape(str(tally.get('since', today)))}: {sum(seen.values())},"
        f" последнее в разделе {html.escape(forum.title)}.\n\n"
        f"Чем подписаны (dkim=pass в Authentication-Results от Gmail):\n{shown}\n\n"
        f"Добавляй только домен самого форума ({html.escape(owns)}) и только сверив"
        " с настоящим письмом форума («Показать оригинал» в Gmail): подделку подписывают"
        " своим доменом так же. Как: в .env"
        f" <code>MAIL_FORUM_DKIM=...,{html.escape(forum.site)}:домен</code> и перезапуск.\n"
        "Общий домен хостинга Discourse или почтового сервиса не добавляй вслепую: им"
        " подписаны письма всех их клиентов. Если форум подписывает только таким, бот"
        f" примет письмо с ним лишь с Message-ID на {host}, а ссылку для карточки возьмёт"
        f" только с {host} - других проверок тогда нет. Сначала сверь в оригинале, что"
        f" From, List-Id и Message-ID называют {host}. Письма - в /mail."
    )


def _signers_of(raw: bytes) -> list[str]:
    """The domains Gmail saw sign a letter, off its headers alone."""
    try:
        msg = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(raw)
    except Exception:
        return []
    return auth.signers(msg)


async def _journal(raw: bytes, uid: int, feed: Feed, verdict: str) -> None:
    # The letter is read again in a thread, as examine() reads it; the write is
    # the loop's, where the database is.
    post, note = await asyncio.to_thread(_skipped, raw, uid, feed)
    if post is not None:
        pipeline.skipped(post, verdict, note)


def _skipped(raw: bytes, uid: int, feed: Feed) -> tuple[Post | None, str | None]:
    """A letter that was turned away, as the journal keeps it, and its note."""
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        subject = _get(msg, "Subject")
        if isinstance(feed, Forum):
            topic_id = _get(msg, H_TOPIC) or _get(msg, "Message-Id") or f"uid:{uid}"
            return _post(msg, feed, subject, _get(msg, H_SENDER), topic_id), subject
        return _li_skipped(msg, feed, subject, uid), _get(msg, "X-LinkedIn-Template")
    except Exception:
        log.warning("letter %s: could not be read for the journal", uid, exc_info=True)
        return None, None


def _li_skipped(msg: EmailMessage, feed: linkedin.Alert, subject: str, uid: int) -> Post:
    """A LinkedIn letter that was not read, as the journal keeps it: the
    subject and whatever jobs could be made out, a line each. Never the body —
    its links carry tokens and its footer the account owner's name."""
    _, _, jobs = linkedin.parse(msg, body_text(msg))
    return Post(
        source=feed.source,
        external_id=_get(msg, "Message-Id") or f"uid:{uid}",
        text="\n".join([subject, *(f"{j.title} · {j.company} · {j.location}" for j in jobs)]),
        url=f"https://www.linkedin.com/jobs/view/{jobs[0].job_id}/" if jobs else "",
        created_at=_sent_at(msg),
    )


async def _cycle(sink: Sink) -> None:
    # What an earlier cycle could not get through to the admins, first: a
    # mailbox that will not answer has nothing to do with Telegram.
    await _owed.tell()
    known = int(mail_store.state("uidvalidity") or 0)
    last_uid = _cursor()
    validity, baseline, letters = await asyncio.to_thread(_fetch_new, known, last_uid)
    # The cursor first, and only then the validity that vouches for it: these
    # are two commits, and a crash in between must not leave a new validity
    # standing behind a cursor from the old numbering — that combination reads
    # as "nothing new, ever".
    if baseline != last_uid:
        mail_store.set_state("last_uid", str(baseline))
    if validity != known:
        mail_store.set_state("uidvalidity", str(validity))
    verdicts: Counter[str] = Counter()
    for uid, raw in letters:
        # The cursor moves per letter, and only after that letter is queued. A
        # failure here — the database locked, the disk full — stops the cycle
        # with the cursor still behind it, so the rest of the batch is read
        # again next minute instead of being walked past. A letter that fails
        # forever therefore blocks the feed and alerts, which beats losing
        # orders quietly; examine() already absorbs the unparsable ones.
        verdicts[await _handle(raw, uid, sink)] += 1
        mail_store.set_state("last_uid", str(uid))
        if uid in _cut:
            # What the fetch left out of it, once the letter is behind us.
            _cut.discard(uid)
            store.bump_platform(NAME, "too_big")
    if letters:
        log.info("%d letter(s): %s", len(letters),
                 ", ".join(f"{n} {name}" for name, n in verdicts.most_common()))


_fails = 0
# When the alert that the mailbox is down was last handed to the admins'
# keeper (_owed), and its text, until the mailbox answers again.
_alerted_at: float | None = None
_down: str | None = None
# For /status: when the last letter of any kind was handled, and how long the
# last new topic took from the forum's outbox to the queue. In memory — "since
# this process started" is what the operator asks about. The models' share of
# the wait is the pipeline's, and /status shows the queue for that.
_last_letter = 0.0
_last_lag: float | None = None
# Whether the admins have been told LinkedIn went quiet. In memory: after a
# restart a silence still going is worth one more message.
_li_alerted = False
# The mailbox's alerts that reached no admin — the unsigned topics', the
# mailbox down and back, LinkedIn's silence — tried again with the cycles
# until one did, at notify.AGAIN's pace (notify.Owed). In memory, like the
# marks above: a restart forgets them, and the bot has logged each whole.
_owed = notify.Owed()


def _mailbox_error(exc: BaseException) -> bool:
    """The mailbox itself broke, as opposed to something after it."""
    return isinstance(exc, (OSError, imaplib.IMAP4.error))


async def _health(exc: BaseException | None) -> None:
    """A dead mailbox looks exactly like a quiet one — same as the LLM, so the
    same treatment: a run of failures reaches the admins, silence does not.

    The alert is handed to the keeper (_owed), which tries it again with the
    cycles, at its pace, until an admin got it: the same text each time, the
    count of failures as it was when it was made, so the bot logs it whole
    once. Every ALERT_EVERY it is said again with the count as it is then,
    in place of the old one if nobody got that yet. Back up, an admin who
    heard it was down hears that it is back; one still owed is taken back,
    and nothing is said."""
    global _fails, _alerted_at, _down
    now = asyncio.get_running_loop().time()
    if exc is None:
        if _fails:
            # Only on the way back up: this runs after every clean cycle.
            log.info("mailbox readable again after %d failed cycle(s)", _fails)
        _fails = 0
        if _down is not None:
            heard = not _owed.drop(_down)
            _alerted_at = _down = None
            if heard:
                await _owed.tell("✅ Почтовый ящик снова читается.")
        return
    _fails += 1
    if _fails < ALERT_AFTER:
        return
    if _alerted_at is not None and now - _alerted_at < ALERT_EVERY:
        return
    mailbox = _mailbox_error(exc)
    hint = (
        f"Проверь app-пароль и IMAP у {html.escape(USER)}"
        if mailbox
        else "Ошибка не почтовая - письма читаются, встало что-то после. Смотри логи."
    )
    if _down is not None:
        _owed.drop(_down)
    _alerted_at, _down = now, (
        f"🚨 <b>{'Почта не читается' if mailbox else 'Разбор почты падает'}</b>\n"
        f"{_fails} ошибок подряд, заказы с форумов стоят.\n\n"
        f"<blockquote expandable>{html.escape(f'{type(exc).__name__}: {exc}'[:600])}"
        f"</blockquote>\n\n{hint}"
    )
    await _owed.tell(_down)


def _li_quiet() -> float | None:
    """How long since a LinkedIn letter was last read, if that is too long.
    Counted from the switch-on when none has been since: a forward broken
    from the first day is the same silence."""
    if not LINKEDIN:
        return None
    since = max(int(mail_store.state(key) or 0) for key in (LI_LAST, LI_SINCE))
    if not since:
        return None
    quiet = time.time() - since
    return quiet if quiet > LI_QUIET else None


def _li_arm() -> None:
    """Start the silence clock when LinkedIn reading is switched on, the first
    time or again after a spell off: the letters that came while it was off
    are not a silence, and none at all from the first day is one."""
    was = mail_store.state("li_on") == "1"
    if LINKEDIN and not was:
        mail_store.set_state(LI_SINCE, str(store.now()))
    if LINKEDIN != was:
        mail_store.set_state("li_on", "1" if LINKEDIN else "0")


async def _li_health() -> None:
    """Silence from LinkedIn is the forwarding broken, and nobody asks /status
    about a feed that is merely quiet. Once per silence, again after it; an
    alert that reached no admin is kept and tried again with the cycles
    (_owed)."""
    global _li_alerted
    quiet = _li_quiet()
    if quiet is None:
        _li_alerted = False
    elif not _li_alerted:
        _li_alerted = True
        await _owed.tell(
            f"🚨 <b>LinkedIn: ни одного прочитанного письма</b> {registry.span(quiet)}.\n"
            "Алерты приходят каждый день - проверь пересылку из личного Gmail"
            f" в {html.escape(USER)} и /mail: письма могут приходить и отсеиваться."
        )


class MailSource:
    name = NAME

    def validate(self) -> None:
        # Against the values this module holds rather than the environment as it
        # stands now: everything above is read at import, so validating the live
        # environment could pass while the adapter runs on an empty password.
        for name, value in (("MAIL_USER", USER), ("MAIL_PASS", PASSWORD)):
            if not value:
                raise SystemExit(f"missing required env var: {name}")
        if POLL < 15:
            raise SystemExit(f"MAIL_POLL {POLL} is too eager for one mailbox")
        # A forum with no domain would take every letter of its for a forgery.
        if _SIGNERS_BAD:
            raise SystemExit(f"MAIL_FORUM_DKIM: not <site>:<domain> of a watched forum: "
                             f"{', '.join(_SIGNERS_BAD)}")
        if missing := sorted({forum.site for forum in FORUMS} - set(SIGNERS)):
            raise SystemExit(f"MAIL_FORUM_DKIM names no domain for {', '.join(missing)}")

    def reads(self) -> list[str]:
        # The forums always; LinkedIn's alerts only while they are read, so
        # nobody is offered a place to keep that brings nothing.
        return [NAME, *([linkedin.SOURCE] if LINKEDIN else [])]

    def titles(self) -> dict[str, str]:
        # The alerts whatever MAIL_LINKEDIN says now: their days in /stats
        # still need a name after it is switched off.
        return {
            **{forum.source: forum.title for forum in FORUMS},
            **{row["source"]: row["title"] for row in mail_store.feeds()},
        }

    def describe(self) -> list[str]:
        now = time.time()
        return [
            *(f"{html.escape(forum.title)} · <code>{forum.source}</code>" for forum in FORUMS),
            *(f"{html.escape(row['title'])} · <code>{row['source']}</code>"
              f" · письмо {registry.span(now - row['last_at'])} назад"
              for row in mail_store.feeds()),
        ]

    def legend(self) -> list[str]:
        return [("Письма с форумов и алерты LinkedIn: новые темы и роли разбираются"
                 " моделями, как сообщения из чатов")]

    def vitals(self) -> list[str]:
        """Under the mailbox's line in /status: the last letter and today's cycles."""
        if _last_letter:
            head = f"последнее письмо {registry.span(time.time() - _last_letter)} назад"
        else:
            head = "с запуска писем не было"
        if _last_lag is not None:
            head += f" · от форума до разбора ~{registry.span(_last_lag)}"
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        line = (f"сегодня: циклов {ops.get('cycle', 0)} · писем {ops.get('letters', 0)}"
                f", не с форумов {ops.get('foreign', 0)}")
        # Failures first, a line of their own, and only when there were any.
        warnings = ([f"⚠️ неудачных циклов: {ops['cycle_fail']}"]
                    if ops.get("cycle_fail") else [])
        if ops.get("too_big"):
            warnings.append(f"⚠️ писем больше {LETTER_MAX // 2**20} МБ: {ops['too_big']},"
                            " прочитано только начало")
        if (quiet := _li_quiet()) is not None:
            warnings.append(f"⚠️ LinkedIn молчит {registry.span(quiet)}: проверь пересылку")
        elif LINKEDIN:
            last = int(mail_store.state(LI_LAST) or 0)
            line += (f" · LinkedIn {registry.span(time.time() - last)} назад" if last
                     else " · от LinkedIn писем ещё не было")
        return [*warnings, head, line]

    def letters(self, limit: int = 10) -> list[str]:
        """The last letters, as /mail prints them. Straight from the journal.

        Never from IMAP: a command that opens its own connection would add
        logins and fetches outside the schedule, and `imaplib` is not thread
        safe — a second connection next to the poll loop is a bug waiting for
        a busy minute. Everything here was already read in a scheduled cycle.

        ✅ is a new topic handed to the models; what they made of it is in
        /stats mail and /last, like any other feed's.
        """
        lines = []
        for row in mail_store.recent_letters(limit):
            when = time.strftime("%d.%m %H:%M", time.localtime(row["at"]))
            # A topic in bold; with none, the verdict in its place, plainly, so
            # it does not read as somebody's subject line.
            title = (f"<b>{html.escape(row['subject'])}</b>" if row["subject"]
                     else html.escape(str(VERDICT_LABELS.get(row["verdict"], row["verdict"]))))
            # "от": the forum's own name may carry a "·" of its own.
            who = f" · от {html.escape(row['sender'])}" if row["sender"] else ""
            # ➖, not ▫️: a white square is invisible on a light theme.
            mark = "✅" if row["verdict"] == "ok" else "➖"
            # The topic first, in bold: it is what the list is scanned for.
            # Rich HTML, where a line break is <br> and never a newline.
            lines.append(
                f"{mark} {title}<br>"
                f"<i>{when} · {html.escape(row['forum'])}{who}</i>"
            )
        return lines

    async def run(self, sink: Sink) -> None:
        """Read the mailbox forever, handing every new topic to `sink`."""
        log.info("reading %s as %s every %ss · forums: %s · LinkedIn alerts %s", FOLDER, USER,
                 POLL, ", ".join(forum.key for forum in FORUMS), "on" if LINKEDIN else "off")
        while True:
            try:
                store.bump_platform(NAME, "cycle")
                await _cycle(sink)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                store.bump_platform(NAME, "cycle_fail")
                store.bump_platform(NAME, "err:imap" if _mailbox_error(exc) else "err:other")
                if _fails:
                    log.warning("mailbox cycle failed again: %s: %s", type(exc).__name__, exc)
                else:
                    # The first one carries the traceback; a mailbox down all
                    # night must not fill the log, which is what the alert is for.
                    log.exception("mailbox cycle failed")
                if _mailbox_error(exc):
                    # Only when the mailbox is the thing that broke: the
                    # connection may be mid-response. A Telegram outage would
                    # otherwise have us renegotiating TLS with Gmail every
                    # minute for hours.
                    await asyncio.to_thread(_close)
                await _health(exc)
            else:
                # A cycle that came back is the mailbox answering; an empty
                # inbox is not a failure and must still read as alive.
                registry.beat(NAME)
                await _health(None)
                await _li_health()
            await asyncio.sleep(POLL)


def build() -> MailSource:
    mail_store.install()
    _li_arm()
    return MailSource()
