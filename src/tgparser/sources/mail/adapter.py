"""Mailbox side: new forum topics, read out of a Gmail inbox over IMAP.

Both forums forbid scripted access to the site itself — the rules say so and
robots.txt closes the section feeds and the search — so nothing here touches
them. What they do send is a letter per new topic in a watched category, to an
account subscribed to it, and reading our own mailbox is nobody else's business.

Read-only twice over: the folder is opened with EXAMINE and every fetch uses
BODY.PEEK, so no letter can be flagged, moved or deleted even by accident. The
inbox is still read from a phone while the bot is young.

The path is deliberately model-free. A forum letter is already one topic with a
title, an author, a link and the post as markdown, so it is filtered on headers,
labelled against a word list and delivered. Neither LLM stage is billed for it.

Polling, not IDLE: the forum itself sits on the mail for about ten minutes, so a
60-second loop costs nothing that matters, and `imaplib` has no IDLE — that
would mean another dependency for latency nobody would notice.

It is a registry source like any other — `SOURCES=telegram,mail` switches it on,
supervise() restarts it, /list and /stats name its feeds — with one difference
that follows from being model-free: it never calls `sink`, because a post that
goes through the sink goes through both model stages. It claims its own topics
instead, and hands the card straight to `notify.deliver_forum`.
"""

import asyncio
import email
import email.policy
import email.utils
import html
import imaplib
import logging
import os
import re
import time
from collections import Counter
from datetime import UTC
from email.message import EmailMessage
from typing import NamedTuple

from ...core import notify, registry, store
from ...core.registry import Sink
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
BODY_CHARS = int(os.environ.get("MAIL_BODY_CHARS", "800"))
# Cycles one letter the server will not hand over may hold the queue up before
# it is skipped. Never zero: a letter is worth a few retries, and never
# unbounded: one of them must not stop the feed for good.
RETRIES = max(1, int(os.environ.get("MAIL_RETRIES", "5")))
# Our own forum account: it posts, and its own posts are not orders.
SELF = os.environ.get("MAIL_SELF", "nightloom")
# Comma separated, because the entries are phrases ("self hosted") as often as
# words. Empty keeps the list in OURS_WORDS below.
OURS_ENV = os.environ.get("MAIL_OURS_WORDS", "")
# Same format: phrases that make a topic a job in somebody's office rather than
# work for a contractor. Empty keeps STAFF_WORDS below.
STAFF_ENV = os.environ.get("MAIL_STAFF_WORDS", "")
ALERT_AFTER = int(os.environ.get("MAIL_ALERT_AFTER", "3"))
ALERT_EVERY = float(os.environ.get("MAIL_ALERT_EVERY", "1800"))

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
    "mail:<key>", so the two boards are counted apart.
    """

    key: str
    title: str
    list_id: str
    categories: tuple[str, ...]
    subject: re.Pattern[str]
    base: str

    @property
    def source(self) -> str:
        return f"{NAME}:{self.key}"


FORUMS = (
    Forum(
        key="n8n",
        title="n8n · Jobs",
        list_id="jobs.community.n8n.io",
        categories=("jobs",),
        subject=re.compile(r"^\s*\[n8n community\]\s*\[jobs\]\s*(?P<title>.+)", re.IGNORECASE | re.DOTALL),
        base="https://community.n8n.io",
    ),
    Forum(
        key="make",
        title="Make · Hire a Pro",
        list_id="hire-help.hire-a-pro.community.make.com",
        categories=("hire a pro/hire help", "hire help"),
        subject=re.compile(
            r"^\s*\[make community\]\s*\[hire a pro/hire help\]\s*(?P<title>.+)", re.IGNORECASE | re.DOTALL
        ),
        base="https://community.make.com",
    ),
)

# Contractors advertising themselves, not clients with work. The tag is the
# forums' own convention; the bare forms catch the ones who skip it.
SELF_PROMO = re.compile(r"\[for hire\]|\[offer\]|\bfor hire\b|\bhire me\b", re.IGNORECASE)

# Stack and shape we actually take. Matched as prefixes, so "monitor" catches
# "monitoring" — see _word_pattern.
OURS_WORDS = (
    "self-host", "self hosted", "docker", "caddy", "nginx", "traefik", "queue", "worker",
    "redis", "postgres", "supabase", "api", "webhook", "stripe", "hmac", "backend",
    "fastapi", "python", "node", "typescript", "migration", "migrate", "cron", "monitor",
    "deploy", "vps", "hetzner", "aws",
)

# A staff job, not a client: it names a place to live or an office to sit in.
# Such a topic is never "ours", whatever stack it lists — n8n Jobs topic 315553
# was a Porto office role ("only if you are based in Porto") full of our words.
# Whole phrases, unlike OURS_WORDS: as a prefix "based in" would also catch the
# "n8n-based integration" half the board is asking for.
STAFF_WORDS = (
    "based in", "on-site", "onsite", "in our office", "relocate", "relocation",
    "full-time employee", "full-time employees",
)

_WORDS = re.compile(r"\w+", re.UNICODE)
# Leading "[n8n Community] [Jobs]" and friends, for a subject that does not match
# the shape we expect.
_TAGS = re.compile(r"^(?:\s*\[[^\]]*\])+")
# Where the forum's own signature starts. Everything below it is the same three
# lines on every letter, and they would eat half of the 800 characters.
_FOOTER = (
    re.compile(r"^\s*\[?Visit Topic\]?", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*To respond,? reply to this email", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*To unsubscribe from these emails", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*Previous Replies\s*$", re.MULTILINE | re.IGNORECASE),
)
_TRAILING_RULE = re.compile(r"(?:\n\s*-{3,}[ \t]*)+\Z")
# Only for the HTML fallback in body_text: Discourse mail is plain enough that
# dropping the tags leaves readable text.
_SCRIPTS = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAGS_HTML = re.compile(r"<[^>]+>")
_URL = re.compile(r"https?://[^\s<>\]]+")


def _norm(text: str) -> str:
    """Words only, lowercase, single-spaced. Punctuation is not a signal here,
    and it is what makes "self-hosted" and "self hosted" the same two tokens."""
    return " ".join(_WORDS.findall(text.lower()))


def _word_pattern(words: tuple[str, ...], whole: bool = False) -> re.Pattern[str]:
    """Prefix matching, bounded on the left only — or whole phrases.

    "monitor" has to catch "monitoring" and "deploy" "deployment", so the right
    side is open. The left boundary is what keeps "api" out of "rapid". `whole`
    closes the right side too, for phrases that must not run on into a word.
    """
    alts = sorted({_norm(w) for w in words if _norm(w)}, key=len, reverse=True)
    if not alts:
        # An empty list would compile to a pattern that matches everything.
        return re.compile(r"(?!)")
    tail = r"(?!\w)" if whole else r"\w*"
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(a) for a in alts) + ")" + tail)


def _listed(env: str, default: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(w.strip() for w in env.split(",") if w.strip()) or default


WORDS = _listed(OURS_ENV, OURS_WORDS)
_OURS = _word_pattern(WORDS)
_STAFF = _word_pattern(_listed(STAFF_ENV, STAFF_WORDS), whole=True)


def label(text: str) -> str:
    """'ours' when the topic names something we actually do and is not a staff
    job in somebody's office, 'any' otherwise."""
    text = _norm(text)
    if _STAFF.search(text):
        return "any"
    return "ours" if _OURS.search(text) else "any"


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
    # changes how it builds List-ID.
    category = _get(msg, H_CATEGORY).strip().lower()
    for forum in FORUMS:
        if category and category in forum.categories:
            return forum
    return None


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
    """The topic's own title, out of '[n8n Community] [Jobs] <title>'.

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
    if part.get_content_type() == "text/html":
        log.warning("no text/plain part, falling back to the HTML one")
        text = html.unescape(_TAGS_HTML.sub(" ", _SCRIPTS.sub(" ", text)))
        text = re.sub(r"[ \t]*\n\s*\n\s*", "\n\n", text)
    return text


def strip_footer(text: str) -> str:
    """Drop the forum's signature block, which is identical on every letter."""
    cut = len(text)
    for mark in _FOOTER:
        if m := mark.search(text):
            cut = min(cut, m.start())
    body = text[:cut].rstrip()
    return _TRAILING_RULE.sub("", body).rstrip()


def clip(text: str, limit: int) -> str:
    """First `limit` characters, cut on a word boundary when one is near."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if (space := cut.rfind(" ")) > limit - 60:
        cut = cut[:space]
    return cut.rstrip() + "…"


def link_of(msg: EmailMessage, forum: Forum, topic_id: str) -> str:
    """The topic's own page. List-Archive carries it; /t/<id> is what Discourse
    itself redirects from, so it works when the header is missing."""
    if m := _URL.search(_get(msg, "List-Archive")):
        return m.group(0)
    return f"{forum.base}/t/{topic_id}" if topic_id.isdigit() else ""


# What each verdict means to the operator reading /mail. Only letters from a
# watched forum are journalled, so `foreign` and `unparsable` never show up.
VERDICT_LABELS = {
    "ok": "новая тема",
    "not_a_post": "дайджест или служебное письмо",
    "reply": "ответ в уже известной теме",
    "self_promo": "исполнитель рекламирует себя",
    "ours": "наш собственный пост",
    "no_topic": "письмо без id темы",
}


def examine(raw: bytes) -> tuple[str, Forum | None, dict | None]:
    """What to do with one letter: (verdict, forum, item).

    Verdicts, in the order they are decided: `foreign` (not one of the watched
    lists), `not_a_post` (a digest or forum admin mail), `reply` (a post inside
    an existing topic), `self_promo` (a contractor advertising), `ours` (our own
    account), `no_topic` (nothing to deduplicate on) and `ok`, the only one that
    carries an item.
    """
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception:
        log.exception("unparsable letter")
        return "unparsable", None, None

    forum = forum_of(msg)
    if forum is None:
        return "foreign", None, None
    if reason := first_post(msg):
        return reason, forum, None

    subject = _get(msg, "Subject")
    if SELF_PROMO.search(subject):
        return "self_promo", forum, None
    sender = _get(msg, H_SENDER)
    # `sender and` is not redundant: with MAIL_SELF left empty, comparing two
    # empty strings would call every letter our own and drop the lot.
    if sender and sender.strip().lower() == SELF.strip().lower():
        return "ours", forum, None

    # Message-Id as a fallback key: without something stable to remember, a
    # re-delivered letter would alert twice.
    topic_id = _get(msg, H_TOPIC) or _get(msg, "Message-Id")
    if not topic_id:
        return "no_topic", forum, None

    title = title_of(subject, forum)
    post = strip_footer(body_text(msg))
    try:
        sent = email.utils.parsedate_to_datetime(_get(msg, "Date"))
        # "-0000" parses without a zone, which .timestamp() would read as the
        # server's local time. RFC 5322 means UTC by it.
        sent_at = (sent if sent.tzinfo else sent.replace(tzinfo=UTC)).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        sent_at = 0.0
    item = {
        # Topic ids are per forum and both boards are in the same low range, so
        # the ledger key has to name the forum too — otherwise one board's topic
        # 4120 would suppress the other's forever.
        "key": f"{forum.source}:{topic_id}",
        "topic_id": topic_id,
        "forum": forum.title,
        "title": title,
        "sender": sender or None,
        "link": link_of(msg, forum, _get(msg, H_TOPIC)),
        "body": clip(post, BODY_CHARS),
        # The whole post, not the 800 characters shown: job posts put the stack
        # in a requirements block at the bottom, which is exactly what the clip
        # cuts off.
        "label": label(f"{title}\n{post}"),
        # When the forum mailed it, so /status can say how long a topic takes
        # from the forum's outbox to a card. 0 when the letter does not say.
        "sent_at": sent_at,
    }
    return "ok", forum, item


# --- IMAP --------------------------------------------------------------------
# imaplib is blocking and not thread-safe, so every call below runs inside
# asyncio.to_thread and poll_loop is the only caller — one cycle at a time,
# never two threads in the same connection.

_conn: imaplib.IMAP4_SSL | None = None
_validity = 0


def _connect() -> imaplib.IMAP4_SSL:
    global _validity
    conn = imaplib.IMAP4_SSL(HOST, PORT, timeout=TIMEOUT)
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
    """One whole letter. PEEK, so the server does not set \\Seen.

    Headers first and the body only for survivors would save a round trip, but
    this mailbox sees a few dozen letters a day and the branch costs more than
    the bytes do.
    """
    typ, dat = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK":
        # Transient as far as we can tell. Raising stops the batch here, so the
        # cursor cannot move past a letter nobody has read.
        raise imaplib.IMAP4.error(f"fetch of uid {uid} answered {typ}")
    for part in dat:
        if isinstance(part, tuple) and len(part) > 1 and part[1]:
            return bytes(part[1])
    # OK, and nothing in it: the letter is gone from the folder, which is what
    # it looks like when someone clears the inbox from their phone mid-cycle.
    log.info("uid %s is no longer in the folder", uid)
    return None


def _fetch_new(known_validity: int, last_uid: int) -> tuple[int, int, list[tuple[int, bytes]]]:
    """Blocking half of one cycle: (uidvalidity, baseline uid, letters)."""
    conn = _ensure()
    if last_uid < 0 or _validity != known_validity:
        # First run, or the mailbox was rebuilt and uids restarted from 1.
        # Either way, start at the newest letter: replaying an inbox as alerts
        # would be a hundred notifications nobody asked for.
        newest = _newest_uid(conn)
        # The uids are about to mean something else, and so are the counts.
        _retries.clear()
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


# Consecutive failures per uid and per topic. Neither a letter the server will
# not hand over nor a card Telegram will not take may hold up the letters behind
# it forever, and which failures are permanent is not something a list of
# exception classes can be trusted to know — so both are simply bounded.
_retries: dict[int, int] = {}
_send_fails: dict[str, int] = {}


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

async def _deliver(forum: Forum, item: dict) -> str:
    """Claim the topic, then send. Answers with what happened to it.

    Claiming first is what stops a crash between the send and the cursor write
    from turning one topic into a stream of identical alerts. It has to be given
    back when the send itself fails, though: the delivery channel swallows a
    dead destination, but an outage raises right past it, and a claimed topic
    with no card sent would be an order lost in silence.

    BaseException, so a shutdown mid-fan-out gives the claim back too. That can
    re-send a card to a destination that already had it when the process comes
    back; the other way round loses the letter outright, and a duplicate is at
    least something you can see.
    """
    global _last_lag
    if not mail_store.claim_topic(item["key"]):
        store.bump(forum.source, "dupes")
        return "dupe"
    try:
        await notify.deliver_forum(item)
    except Exception as exc:
        if _attempts_left(_send_fails, item["key"], RETRIES):
            mail_store.release_topic(item["key"])
            raise
        # Enough. The claim stays this time, so the card is not tried again —
        # whatever Telegram objects to about it will not be fixed by a sixth
        # attempt, and the letters behind it are still waiting.
        _send_fails.pop(item["key"], None)
        # `failed`, not `dropped`: this one was a real order and it was lost on
        # the way out. Counting it next to the self-promo the filter threw away
        # is how an outage hides inside a healthy-looking "мимо" column.
        store.bump(forum.source, "failed")
        log.error(
            "giving up on topic %s after %d failed sends: %s: %s",
            item["key"], RETRIES, type(exc).__name__, exc,
        )
        return "failed"
    except BaseException:
        mail_store.release_topic(item["key"])
        raise
    _send_fails.pop(item["key"], None)
    store.bump(forum.source, "orders")
    # "Наш" against "общий" is the question the mailbox is read to answer, and
    # without this it was only ever on the cards themselves.
    store.bump(forum.source, f"label:{item['label']}")
    if item.get("sent_at"):
        _last_lag = time.time() - item["sent_at"]
    log.info("new topic %s · %s · %s", item["key"], item["label"], item["title"][:80])
    return "sent"


async def _handle(raw: bytes, uid: int = 0) -> str:
    """What one letter turned out to be.

    The verdict is returned rather than logged here: a busy inbox is dozens of
    letters a cycle, and the useful line is the breakdown of a whole batch.
    """
    global _last_letter
    _last_letter = time.time()
    store.bump_platform(NAME, "letters")
    verdict, forum, item = examine(raw)
    if forum is None:
        # Everything else in the inbox: password resets, digests, people writing
        # to the address. Not counted against a forum, because it is not theirs
        # — but counted, because a forum that changed its List-Id lands here and
        # would otherwise vanish from every report without a trace.
        store.bump_platform(NAME, "foreign")
        return verdict
    # The journal is written before anything can fail below, so a letter that
    # breaks delivery still shows up in /mail — that is precisely the one the
    # operator is looking for. Titles are only known for `ok`: every other
    # verdict is decided before examine() gets that far.
    mail_store.log_letter(
        forum.title, verdict, uid,
        subject=(item or {}).get("title", ""),
        sender=(item or {}).get("sender"),
        topic_id=(item or {}).get("topic_id"),
    )
    # Counted per read, not per letter: a cycle that fails part-way is read
    # again, so a letter can be counted twice. Bounded by MAIL_RETRIES, and the
    # alternative — counting only what survives — would hide the letters that
    # never do.
    store.bump(forum.source, "seen")
    if item is None:
        store.bump(forum.source, "dropped")
        # Every verdict, not only self_promo: "forty letters, two cards" is a
        # question /stats can only answer if it can say the other thirty-eight
        # were replies. `self_promo` lands in the same bucket a freelancer
        # advertising in a Telegram chat does.
        store.bump(forum.source, f"rej:{verdict}")
        return verdict
    store.bump(forum.source, "passed")
    return await _deliver(forum, item)


async def _cycle() -> None:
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
        # The cursor moves per letter, and only after that letter is done. A
        # failure here — Telegram down, the database locked — stops the cycle
        # with the cursor still behind it, so the rest of the batch is read
        # again next minute instead of being walked past. A letter that fails
        # forever therefore blocks the feed and alerts, which beats losing
        # orders quietly; examine() already absorbs the unparsable ones.
        verdicts[await _handle(raw, uid)] += 1
        mail_store.set_state("last_uid", str(uid))
    if letters:
        log.info("%d letter(s): %s", len(letters),
                 ", ".join(f"{n} {name}" for name, n in verdicts.most_common()))


_fails = 0
_alerted_at: float | None = None
# For /status: when the last letter of any kind was handled, and how long the
# last delivered topic took from the forum's outbox to its card. In memory —
# "since this process started" is what the operator asks about.
_last_letter = 0.0
_last_lag: float | None = None


def _mailbox_error(exc: BaseException) -> bool:
    """The mailbox itself broke, as opposed to something after it."""
    return isinstance(exc, (OSError, imaplib.IMAP4.error))


async def _health(exc: BaseException | None) -> None:
    """A dead mailbox looks exactly like a quiet one — same as the LLM, so the
    same treatment: a run of failures reaches the admins, silence does not."""
    global _fails, _alerted_at
    now = asyncio.get_running_loop().time()
    if exc is None:
        if _fails:
            # Only on the way back up: this runs after every clean cycle.
            log.info("mailbox readable again after %d failed cycle(s)", _fails)
        _fails = 0
        if _alerted_at is not None:
            _alerted_at = None
            await notify.alert("✅ Почтовый ящик снова читается.")
        return
    _fails += 1
    if _fails < ALERT_AFTER:
        return
    if _alerted_at is not None and now - _alerted_at < ALERT_EVERY:
        return
    _alerted_at = now
    mailbox = _mailbox_error(exc)
    hint = (
        f"Проверь app-пароль и IMAP у {html.escape(USER)}"
        if mailbox
        else "Ошибка не почтовая — письма читаются, встало что-то после. Смотри логи."
    )
    await notify.alert(
        f"🚨 <b>{'Почта не читается' if mailbox else 'Разбор почты падает'}</b>\n"
        f"{_fails} ошибок подряд, заказы с форумов стоят.\n\n"
        f"<code>{html.escape(f'{type(exc).__name__}: {exc}')[:600]}</code>\n\n{hint}"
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

    def titles(self) -> dict[str, str]:
        return {forum.source: forum.title for forum in FORUMS}

    def describe(self) -> list[str]:
        return [
            f"📬 {html.escape(forum.title)} · <code>{forum.source}</code>"
            for forum in FORUMS
        ]

    def legend(self) -> list[str]:
        return ["📬 письма с форумов — разбираются без моделей, настраиваются в .env"]

    def vitals(self) -> list[str]:
        """Under the mailbox's line in /status: the last letter and today's cycles."""
        if _last_letter:
            head = f"последнее письмо {registry.span(time.time() - _last_letter)} назад"
        else:
            head = "с запуска писем не было"
        if _last_lag is not None:
            head += f" · от форума до карточки ~{registry.span(_last_lag)}"
        today = store.day()
        ops = store.platform_stats(today, today).get(NAME, {})
        line = (f"сегодня: циклов {ops.get('cycle', 0)} · неудачных {ops.get('cycle_fail', 0)}"
                f" · писем {ops.get('letters', 0)}, не с форумов {ops.get('foreign', 0)}")
        return [head, line]

    def letters(self, limit: int = 10) -> list[str]:
        """The last letters, as /mail prints them. Straight from the journal.

        Never from IMAP: a command that opens its own connection would add
        logins and fetches outside the schedule, and `imaplib` is not thread
        safe — a second connection next to the poll loop is a bug waiting for
        a busy minute. Everything here was already read in a scheduled cycle.
        """
        lines = []
        for row in mail_store.recent_letters(limit):
            when = time.strftime("%d.%m %H:%M", time.localtime(row["at"]))
            title = row["subject"] or VERDICT_LABELS.get(row["verdict"], row["verdict"])
            who = f" · {html.escape(row['sender'])}" if row["sender"] else ""
            mark = "✅" if row["verdict"] == "ok" else "▫️"
            lines.append(
                f"{mark} <i>{when}</i> · {html.escape(row['forum'])}{who}\n"
                f"   {html.escape(str(title))}"
            )
        return lines

    async def run(self, sink: Sink) -> None:
        """Read the mailbox forever. `sink` is deliberately unused — see the
        module docstring: a forum letter is already one topic, and paying for
        two model stages to learn that again is the one thing this path avoids.
        """
        log.info("reading %s as %s every %ss · forums: %s", FOLDER, USER, POLL,
                 ", ".join(forum.key for forum in FORUMS))
        while True:
            try:
                store.bump_platform(NAME, "cycle")
                await _cycle()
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
            await asyncio.sleep(POLL)


def build() -> MailSource:
    mail_store.install()
    return MailSource()
