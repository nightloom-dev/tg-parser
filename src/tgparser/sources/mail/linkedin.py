"""LinkedIn job alerts: the second kind of letter in the mailbox.

The alerts are set up on a personal LinkedIn account, whose Gmail forwards them
to the mailbox the forums already write to, so they arrive over the same
connection, behind the same cursor and the same read-only guarantees. Nothing
here touches linkedin.com: its rules forbid it, as the forums' do.

Pure functions over a parsed letter, no IMAP. A letter is a digest of at most
six jobs, each a title, a company and a location, and nothing else: no
description, no rate, no remote flag beyond what someone wrote into the title.
Whether one of them is work for us is the models' question, as for a forum
topic.

The letter's links carry tokens and its footer names the account's owner, so
neither leaves this module: a post's link is rebuilt from the job id, its text
is the three lines of the block, and the footer is cut before anything is read.
"""

import logging
import re
from email.message import EmailMessage
from email.utils import parseaddr
from typing import NamedTuple

from ...core.models import Post

log = logging.getLogger(__name__)

SENDER = "jobalerts-noreply@linkedin.com"
# A feed per alert is `mail:li:<savedSearchId>`; letters that name no alert
# are counted here.
SOURCE = "mail:li"
# Digest and confirmation: the same body, a different head, and both carry
# real jobs. A template outside this set is still read (see parse).
TEMPLATES = frozenset({"email_job_alert_digest_01", "email_job_alert_confirmation_01"})
# The receiving server, whose Authentication-Results is the top one. Every one
# below it was written upstream, where a forger can write anything.
AUTHSERV = "mx.google.com"
# Lines LinkedIn adds under a job's location. Not the job's, and not the model's.
FLAGS = frozenset({"This company is actively hiring", "Apply with resume & profile"})

_DIGEST = re.compile(r"Your job alert for (?P<query>.+) in (?P<place>.+)")
_CREATED = re.compile(r"Your job alert has been created: ?(?P<query>.+) in (?P<place>.+?)\.?")
# The head's second line: the count in a digest, a promise in a confirmation.
_SECOND = re.compile(r"(?P<new>\d+\+?) new jobs? match|You.ll receive", re.IGNORECASE)
_RULE = re.compile(r"-{20,}")
# The head's third line in the digests of November 2026: a link to the alert's
# settings that logs its holder in. Under the count, so it ran into the first
# job's block as its title — and its token into the models.
_MANAGE = re.compile(r"Manage alerts:")
_VIEW = re.compile(r"View job: ?(?P<url>\S+)")
_JOB_ID = re.compile(r"/jobs/view/(\d+)")
# Where the alert id is, in the order it is looked for: List-Unsubscribe and
# the confirmation's links say savedSearchId, a digest's tracking says ssid_.
_ALERT_ID = (re.compile(r"savedSearchId=(\d+)"), re.compile(r"ssid_(\d+)"))
_SIGNER = re.compile(r"header\.(?:i=[^\s@;]*@|d=)([^\s;()]+)")
# A comment in a result, "(...)": free text, never a property to believe.
_COMMENT = re.compile(r"\([^()]*\)")
# The footer starts here: the search link, then the owner's name and headline.
FOOTER = "See all jobs"


class Job(NamedTuple):
    job_id: str
    title: str
    company: str
    location: str
    # The block's lines when they were not the usual three. Which one is the
    # title is then a guess, so the job is read as it stands and on its own:
    # not merged with another, not keyed by a role it may not be.
    odd: tuple[str, ...] = ()


class Alert(NamedTuple):
    """One saved search, as one of its letters states it. Also the feed the
    letter is counted under, which is why it has a source and a title."""

    # savedSearchId, "" when the letter does not say (or is not trusted to).
    id: str
    query: str = ""
    place: str = ""
    # "22", "30+": how many new jobs the alert says it found. "" in a
    # confirmation, which does not count them.
    new: str = ""
    # How many of them the letter shows: six at most, whatever `new` says.
    shown: int = 0
    # Job blocks that could not be read at all: no job id in the link, or no
    # lines above it. Counted and journalled, since they are jobs lost.
    dropped: int = 0

    @property
    def source(self) -> str:
        return f"{SOURCE}:{self.id}" if self.id else SOURCE

    @property
    def title(self) -> str:
        if not self.id:
            return "LinkedIn · без id алерта"
        return f"LinkedIn · {self.query or '?'} · {self.place or '?'}"


def _header(msg: EmailMessage, name: str) -> str:
    try:
        return " ".join(str(msg.get(name, "")).split())
    except (LookupError, UnicodeError, ValueError):
        return ""


def is_alert(msg: EmailMessage) -> bool:
    """From LinkedIn's job alerts. Says nothing about whether it really is."""
    return parseaddr(_header(msg, "From"))[1].lower() == SENDER


def signed(msg: EmailMessage) -> bool:
    """Whether the receiving server found LinkedIn's DKIM signature valid.

    Without this a letter with a forged From would become an order. Only the
    top Authentication-Results counts, and only if Gmail wrote it: the
    forwarding hop does not break the signature (26 letters of 26 pass), and
    anything further down could have come with the letter.
    """
    try:
        results = msg.get_all("Authentication-Results") or []
        top = " ".join(str(results[0]).split()).lower() if results else ""
    except (LookupError, UnicodeError, ValueError):
        return False
    authserv, _, rest = top.partition(";")
    if authserv.split()[:1] != [AUTHSERV]:
        return False
    for result in rest.split(";"):
        result = _COMMENT.sub(" ", result)
        if not result.strip().startswith("dkim=pass"):
            continue
        for domain in _SIGNER.findall(result):
            if domain == "linkedin.com" or domain.endswith(".linkedin.com"):
                return True
    return False


def _head(lines: list[str]) -> tuple[str, str, str, int]:
    """(query, place, new, where the jobs start) from the letter's two-line head.

    The place is split off at the last " in ": a query can hold one of its own.
    """
    for at, line in enumerate(lines):
        m = _DIGEST.fullmatch(line) or _CREATED.fullmatch(line)
        if not m:
            continue
        nxt = next((i for i in range(at + 1, len(lines)) if lines[i]), len(lines))
        second = _SECOND.match(lines[nxt]) if nxt < len(lines) else None
        if second is None:
            # Not a line the head is known to have: it may be the first job's
            # title, and swallowing it would shift that block by a line.
            return m["query"], m["place"], "", at + 1
        return m["query"], m["place"], second["new"] or "", nxt + 1
    return "", "", "", 0


def _jobs(lines: list[str]) -> tuple[list[Job], int]:
    """Every job block, and how many could not be read: the lines above
    `View job: <url>`, back to the last rule. Title, company, location, then
    flags, which are dropped."""
    jobs: list[Job] = []
    block: list[str] = []
    dropped = 0
    for line in lines:
        if _RULE.fullmatch(line):
            block = []
            continue
        view = _VIEW.match(line)
        if view is None:
            if line:
                block.append(line)
            continue
        fields = [f for f in block if f not in FLAGS and not _MANAGE.match(f)]
        block = []
        job_id = _JOB_ID.search(view["url"])
        if job_id is None or not fields:
            log.warning("LinkedIn job block not understood: %d line(s), id %s",
                        len(fields), "found" if job_id else "missing")
            dropped += 1
            continue
        if len(fields) == 3:
            jobs.append(Job(job_id[1], *fields))
            continue
        # A flag LinkedIn has started adding, a banner above the title, a head
        # that was not recognised: a line too many or too few, and no telling
        # which. Read as it stands — a guess here would merge two companies'
        # jobs and key the next one's under a role neither of them is.
        log.warning("LinkedIn job %s: %d line(s) where 3 were expected: %r",
                    job_id[1], len(fields), [f[:60] for f in fields])
        jobs.append(Job(job_id[1], fields[0], "", "", tuple(fields)))
    return jobs, dropped


def _alert_id(msg: EmailMessage, text: str) -> str:
    for where in (_header(msg, "List-Unsubscribe"), text):
        for pattern in _ALERT_ID:
            if m := pattern.search(where):
                return m[1]
    return ""


def parse(msg: EmailMessage, text: str) -> tuple[str, Alert, list[Job]]:
    """(verdict, alert, jobs) for a letter from LinkedIn's job alerts.

    `ok`, or why not: `li_unsigned` (no valid LinkedIn signature: its alert id
    is not believed, and nothing of it is queued), `li_template` (a template
    we do not know, with no jobs in it) or `li_empty` (a known template and no
    jobs: the format changed). Jobs are returned whatever the verdict, for the
    journal; only `ok` ones go anywhere else.

    The template is a hint, not a gate: a renamed template whose body still
    reads as jobs is delivered and logged. A letter with jobs and no alert id
    is delivered too, under SOURCE. The id is for the per-alert statistics,
    and statistics are not worth an order.
    """
    # The footer goes first, before even the head is looked for: in a letter
    # read off its HTML part the head and the owner's name can share a line.
    body = text.split(FOOTER, 1)[0]
    lines = [" ".join(line.split()) for line in body.splitlines()]
    query, place, new, start = _head(lines)
    jobs, dropped = _jobs(lines[start:])
    alert = Alert(_alert_id(msg, text), query, place, new, len(jobs), dropped)
    template = _header(msg, "X-LinkedIn-Template")
    if not signed(msg):
        log.warning("LinkedIn letter (%s) without LinkedIn's signature, not read: %d job(s)",
                    template, len(jobs))
        return "li_unsigned", alert._replace(id=""), jobs
    if not jobs:
        if template in TEMPLATES:
            log.warning("LinkedIn letter (%s) with no jobs in it: has the format changed?",
                        template)
            return "li_empty", alert, jobs
        log.warning("LinkedIn letter in template %r, no jobs in it", template)
        return "li_template", alert, jobs
    if template not in TEMPLATES:
        log.warning("LinkedIn template %r is new, its %d job(s) read anyway", template, len(jobs))
    if not alert.id:
        log.warning("LinkedIn letter names no alert: %d job(s) under %s", len(jobs), SOURCE)
    if not query:
        log.warning("LinkedIn letter without the usual head: %d job(s)", len(jobs))
    return "ok", alert, jobs


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def role_key(post: Post) -> str:
    """The ledger key of a role: one company, one title, whichever city and
    whichever alert brought it. One role is often six job ids, one a city.

    A job read as it stood (Job.odd) has no company it is sure of, and so no
    role: it is keyed by its own id. Every other one has a company, since an
    empty line is never one of a block's three.
    """
    if post.author is None:
        return f"mail:linkedin:job:{post.external_id}"
    return f"mail:linkedin:{_norm(post.author)}|{_norm(post.raw['title'])}"


def posts(alert: Alert, jobs: list[Job], sent_at: int) -> list[Post]:
    """A post per role in the letter: the same company and title in four
    cities is one post with four locations, not four runs of stage 1."""
    roles: dict[tuple[str, str], list[Job]] = {}
    for job in jobs:
        key = ("", job.job_id) if job.odd else (_norm(job.company), _norm(job.title))
        roles.setdefault(key, []).append(job)
    where = f" for “{alert.query}” in {alert.place}" if alert.query else ""
    about = (f"A job listing from a LinkedIn job alert{where}: only the title, company"
             " and location; the description is on LinkedIn and is not read.")
    out = []
    for same in roles.values():
        first = same[0]
        places = list(dict.fromkeys(job.location for job in same if job.location))
        lines = first.odd or (first.title, first.company, *places)
        out.append(Post(
            source=alert.source,
            external_id=first.job_id,
            text="\n".join(filter(None, lines)),
            # Rebuilt from the id: the link in the letter carries tokens.
            url=f"https://www.linkedin.com/jobs/view/{first.job_id}/",
            # The company is who is hiring, and what «Блок» silences: an agency
            # that floods an alert is one block.
            author=first.company or None,
            author_id=f"li/{_norm(first.company)}" if first.company else None,
            # The letter's date: the job's own is not in it.
            created_at=sent_at,
            about=about,
            # The letter has no description and linkedin.com is not read: a
            # staff vacancy from here would be a card with nothing to act on.
            title_only=True,
            raw={"title": first.title, "job_ids": list(dict.fromkeys(j.job_id for j in same)),
                 "alert": alert.id},
        ))
    return out
