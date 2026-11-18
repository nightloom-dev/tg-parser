"""Reading a job board: one HTTP client, and a reader per form a board
publishes its listings in.

Every board answers with the latest N listings and no way to ask for those
after a given one, so nothing here keeps a cursor: the client fetches, the
reader turns the answer into `Listing`s, and the adapter decides which of them
are new. A board that keeps validators (ETag, Last-Modified) is asked whether
anything changed first, and a 304 costs nothing; the validators are the
adapter's to keep, and only once what they cover has been handed over.

The parsers are the standard library's: `xml.etree` for RSS — expat refuses
external entities and caps entity expansion, which is what a hostile feed would
try — and `json` for the APIs.
"""

import asyncio
import base64
import binascii
import html
import ipaddress
import json
import logging
import random
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote, quote_plus

import aiohttp

from .boards import Board

log = logging.getLogger(__name__)

USER_AGENT = "tg-parser/0.1 (+https://github.com/nightloom-dev/tg-parser)"
TIMEOUT = 60.0
# The biggest answer read. Remote OK's, the heaviest, is ~640 KB; ten times
# that is not a feed any more, and is not read into memory to find out.
MAX_BYTES = 8 * 1024 * 1024
# A board is read every few minutes at most, so a failed request is usually a
# blip: two quick retries cost less than an interval lost to one.
RETRIES = 2
RETRY_BASE = 10.0
# The longest wait a retry sits through. A Retry-After beyond it is left to the
# adapter's interval rather than shortened to fit.
RETRY_MAX = 120.0


class BoardError(RuntimeError):
    """The read failed. Transient unless it is a BoardFatal.

    `kind` names what went wrong in one word — `429`, `5xx`, `timeout`, `net`,
    `notfeed` — which is what the statistics file the attempt under.
    """

    kind = "error"

    def __init__(self, message: str = "", *, kind: str | None = None,
                 status: int | None = None) -> None:
        super().__init__(message)
        if kind:
            self.kind = kind
        self.status = status
        #: How long the server asked to be left alone, when it said.
        self.retry_after: float | None = None


class BoardFatal(BoardError):
    """An answer waiting will not change: the feed is gone (404, 410), the key
    is refused (401, 403, or a redirect to the page that sells one), the
    request is one the board does not take. Retried at the next interval, not
    at once, and the admins are told."""

    kind = "fatal"


@dataclass(slots=True)
class Listing:
    """One opening as a board lists it, in the board's own words."""

    #: The board's id for it: stable for as long as the listing is up.
    id: str
    title: str
    #: The link its terms ask for: the listing on the board, or its apply URL.
    url: str
    company: str = ""
    location: str = ""
    salary: str = ""
    #: Full-time, contract, freelance — as the board spells it.
    kind: str = ""
    tags: tuple[str, ...] = ()
    #: The description as plain text. Empty when the board gives none.
    body: str = ""
    #: When it went up, in epoch seconds. 0 when the board does not say.
    at: int = 0
    #: What the board said about it, less the description, for debugging.
    raw: dict = field(default_factory=dict)


class Found(list):
    """A reader's listings, and how many entries of the answer it could not
    make one of — no id, no title, no link, or a shape it never met. Those are
    lost with no post to journal, so the adapter counts them."""

    dropped = 0


@dataclass(slots=True)
class Answer:
    #: None when the board said nothing changed since the validators were taken.
    listings: list[Listing] | None
    #: (ETag, Last-Modified) of this answer, to send with the next read.
    validators: tuple[str, str] = ("", "")
    #: Entries of the answer the reader could not read as a listing.
    dropped: int = 0


# --- text ----------------------------------------------------------------------

# What is cut whole, contents and all. Found by hand rather than by one
# pattern: `<script\b.*?</script>` over a description with many an unclosed
# `<script` rescans the rest of it from each one, and a hostile feed's 160 KB
# would hold the event loop for seconds.
_CODE = re.compile(r"<(script|style)\b|<!--", re.IGNORECASE)
_CODE_END = {"script": re.compile(r"</script\s*>", re.IGNORECASE),
             "style": re.compile(r"</style\s*>", re.IGNORECASE),
             None: re.compile(r"-->")}
_ITEM = re.compile(r"<li\b[^>]*>", re.IGNORECASE)
_BREAK = re.compile(
    r"</?(?:p|div|h[1-6]|ul|ol|li|tr|table|section|article|blockquote|pre|hr)\b[^>]*>"
    r"|<br\s*/?>", re.IGNORECASE)
# `[^<>]`, not `[^>]`: a bare "<" with no ">" after it ends at the next tag
# instead of scanning to the end of the text for every one of them.
_TAG = re.compile(r"<[^<>]*>")
# Markup that survived a pass: a description escaped twice, as two of Remote
# OK's are, comes out of the first one as HTML. Only real tags are matched, so
# "budget <$500" in plain text is left alone.
_LEFT_TAG = re.compile(
    r"</?(?:p|div|span|br|ul|ol|li|strong|em|b|i|u|a|h[1-6])\b[^<>]*>", re.IGNORECASE)
_SPACES = re.compile(r"[ \t\r\f\v\xa0]+")
_BLANK_RUN = re.compile(r"\n{3,}")
# CryptoJobsList opens every description with its own category links
# ("Tags: Web3 Jobs • Blockchain Senior Jobs • …"), not closed before the text
# starts. They are the board's navigation, not the employer's words.
_LINK_TAGS = re.compile(
    r"Tags:\s*(?:<a\b[^>]*>[^<]*</a>\s*(?:•|&bull;|&#8226;)?\s*)+", re.IGNORECASE)
# And closes it with "<strong>Apply here</strong> 👉 <a>the title</a>" — or in
# markdown, "**Apply here** 👉 [the title](link)" — as often as not glued to
# the employer's last sentence with no break between: cut in the markup, where
# its tags still say where it starts.
_APPLY_HERE = re.compile(
    r"(?:<(?:strong|b)>\s*|\*\*)?Apply here\s*(?:</(?:strong|b)>\s*|\*\*\s*)?(?:👉|&#128073;)\s*"
    r"(?:<a\b[^>]*>.*?</a>|\[[^\]\n]*\]\([^)\s]*\))?\s*(?:</p>)?\s*$",
    re.IGNORECASE | re.DOTALL)
# A board's own fields written into the top of the description, as Hashtag Web3
# does: "Company: Bullish", "Position: …". Lifted out into the listing's
# fields, so that a description that is nothing else reads as empty.
_FIELD = re.compile(
    r"^(company|position|location|category|salary|job type|type):\s*(\S.*)$", re.IGNORECASE)
# Which of a listing's fields a lifted line speaks for.
_FIELD_OF = {"job type": "type"}
# Remote OK's closing paragraph on every listing: a word to quote when applying
# and a tag that is "R" and the reader's own IP address in base64. Read by this
# server, it is this server's address, and the card would hand it to every
# user — so it goes, whatever word and tag it carries.
_REMOTEOK_TAG = re.compile(
    r"Please mention the word\b.*?see they(?:'|&#39;|&#x27;|’)re human\.?",
    re.IGNORECASE | re.DOTALL)
# And should that paragraph ever be worded otherwise, the tag itself: "R" and
# base64 that decodes to an IP address, bare or after "#", wherever it is.
_IP_TAG = re.compile(r"#?\bR([A-Za-z0-9+/]{6,}={0,2})(?![A-Za-z0-9+/=])")
# A board's own last line, pointing at itself: Hashtag Web3's "View full job
# details and apply on Hashtag Web3", CryptoJobsList's "Apply here 👉 <title>"
# when it does stand on a line of its own. An employer's own "Apply here: …"
# is the employer's, and stays.
_SIGN_OFF = re.compile(r"^(?:view full job details\b|apply here\s*👉)", re.IGNORECASE)
# Text written as UTF-8, read as Latin-1 and written again: "â\x80\x94" for
# "—". Remote OK's API serves four listings in five that way.
_MOJIBAKE = re.compile(r"(?:[\xc2-\xf4][\x80-\xbf]{1,3})+")


def _drop_code(markup: str) -> str:
    out, pos = [], 0
    while opened := _CODE.search(markup, pos):
        out.append(markup[pos:opened.start()])
        closed = _CODE_END[opened.group(1) and opened.group(1).lower()].search(
            markup, opened.end())
        if closed is None:
            # Never closed: the rest of it is the script, or the comment.
            return "".join(out)
        pos = closed.end()
    out.append(markup[pos:])
    return "".join(out)


def plain(markup: str) -> str:
    """A description's HTML as text: paragraphs and list items kept, links
    as their visible text, images and scripts gone.

    Tags come off before entities, for the reason reddit's `plain` spells out:
    "budget &lt;$500" unescaped first is "budget <$500", and the tag pattern
    would eat the budget.
    """
    text = _strip(markup)
    if _LEFT_TAG.search(text):
        text = _strip(text)
    return text


def _strip(markup: str) -> str:
    text = _ITEM.sub("\n• ", _drop_code(markup))
    text = _TAG.sub("", _BREAK.sub("\n", text))
    lines = (_SPACES.sub(" ", line).strip() for line in html.unescape(text).split("\n"))
    # An empty <li> — Stripe's postings carry a few — leaves a bullet alone.
    text = "\n".join(line for line in lines if line != "•")
    return _BLANK_RUN.sub("\n\n", text).strip()


def describe(markup: str, have: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """(the description as text, the fields a board wrote at its top).

    `have` is what the listing's own fields already say. A line at the top is
    lifted out only when it says no more than they do, or fills one that is
    empty, which the caller then takes from the second half of the answer; a
    line that says something else — "Location: Ohio residents only" under a
    location of "Remote" — stays in the text, and so does all that follows.
    """
    have = have or {}
    lines = plain(_APPLY_HERE.sub("", _LINK_TAGS.sub("", markup))).split("\n")
    lifted: dict[str, str] = {}
    while lines and (match := _FIELD.match(lines[0])):
        key, value = match.group(1).lower(), match.group(2).strip()
        known = have.get(_FIELD_OF.get(key, key), "")
        if known and value.casefold() not in known.casefold():
            break
        lifted.setdefault(key, value)
        lines.pop(0)
        while lines and not lines[0]:
            lines.pop(0)
    while lines and (not lines[-1] or _SIGN_OFF.match(lines[-1])):
        lines.pop()
    return "\n".join(lines).strip(), lifted


def mend(text: str) -> str:
    """Text with its double-encoded runs read back as the UTF-8 they were.
    A run that is not valid UTF-8 as bytes is left as it is: it was Latin-1
    to begin with."""
    def back(match: re.Match) -> str:
        try:
            return match.group(0).encode("latin-1").decode("utf-8")
        except UnicodeError:
            return match.group(0)
    return _MOJIBAKE.sub(back, text)


def unmark(text: str) -> str:
    """Remote OK's description without the reader's IP address in it."""
    text = _REMOTEOK_TAG.sub("", text)

    def ip(match: re.Match) -> str:
        try:
            decoded = base64.b64decode(match.group(1), validate=True).decode("ascii")
            ipaddress.ip_address(decoded)
        except (binascii.Error, UnicodeError, ValueError):
            return match.group(0)
        return ""
    return _IP_TAG.sub(ip, text)


# Dates past this are no dates: 2100-01-01.
_LATEST = 4_102_444_800


def when(value: object) -> int:
    """A board's date as epoch seconds, or 0 when it is not one.

    Every board writes its own: RFC 822 in RSS, epoch seconds or ISO 8601 in the
    APIs, and web3.career warns that its format "may vary between listings".
    A date nobody can read costs the date, not the listing — never the read:
    "²" is a digit to `str.isdigit`, JSON has an Infinity, and 5000 digits are
    past what `int` takes.
    """
    if isinstance(value, bool) or value is None:
        return 0
    try:
        if isinstance(value, int | float):
            number = int(value)
        else:
            text = str(value).strip()
            if not text:
                return 0
            if not (text.isascii() and text.isdigit()):
                return _date(text)
            if len(text) > 16:
                return 0
            number = int(text)
    except (ValueError, OverflowError):
        return 0
    # Milliseconds, as JavaScript writes them.
    if number > 10**11:
        number //= 1000
    return number if 0 < number < _LATEST else 0


def _date(text: str) -> int:
    for parse in (parsedate_to_datetime, _iso, _spaced):
        try:
            moment = parse(text)
        except (TypeError, ValueError, IndexError, OverflowError, AttributeError):
            continue
        if moment is None:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        try:
            stamp = int(moment.timestamp())
        except (OverflowError, OSError, ValueError):
            return 0
        return stamp if 0 < stamp < _LATEST else 0
    return 0


def _iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _spaced(text: str) -> datetime:
    # "2026-11-18 13:03:52 +0000", web3.career's own pages.
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")


def _text(value: object) -> str:
    return _SPACES.sub(" ", html.unescape(str(value or ""))).strip()


# --- readers -------------------------------------------------------------------

def _local(tag: str) -> str:
    """An element's name without its namespace: `media:location` is `location`."""
    return tag.rsplit("}", 1)[-1]


def _each(entries: Iterable, build: Callable[[object], Listing | None], board: str) -> Found:
    """Every entry of an answer that makes a listing. One that does not — it
    lacks an id, a title or a link, or `build` meets a shape it never saw — is
    logged and counted, and costs that listing, not the read: the rest of the
    answer is the board's news all the same."""
    found = Found()
    for entry in entries:
        try:
            listing = build(entry)
        except Exception:
            # One listing's surprise is that listing's.
            log.exception("%s: a listing that could not be read, skipped: %s",
                          board, str(entry)[:200])
            listing = None
        if listing is None:
            found.dropped += 1
        else:
            found.append(listing)
    return found


def rss(body: bytes) -> Found:
    """An RSS 2.0 feed. What a board adds to the standard fields is read by
    name, whatever namespace it is in: Remotive's `company`, `location`, `type`
    and `jobId`, CryptoJobsList's `dc:creator`, `media:location` and
    `media:canonical`."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise BoardError(f"not RSS ({exc}): starts {_head(body)!r}", kind="notfeed") from exc
    if _local(root.tag) != "rss" or root.find("channel") is None:
        raise BoardError(f"not an RSS feed: <{_local(root.tag)}>", kind="notfeed")
    return _each((item for item in root.iter() if _local(item.tag) == "item"), _rss_item, "rss")


def _rss_item(item: ET.Element) -> Listing | None:
    fields: dict[str, str] = {}
    for child in item:
        if (text := (child.text or "").strip()) and _local(child.tag) not in fields:
            fields[_local(child.tag)] = text
    have = {
        "position": _text(fields.get("title")),
        "company": _text(fields.get("company") or fields.get("creator")),
        "location": _text(fields.get("location")),
        "salary": _text(fields.get("salary")),
        "type": _text(fields.get("type")),
        "category": _text(fields.get("category")),
    }
    body_text, lifted = describe(fields.get("description", ""), have)
    external_id = fields.get("guid") or fields.get("jobId") or fields.get("link") or ""
    url = fields.get("canonical") or fields.get("link") or ""
    title = have["position"] or _text(lifted.get("position"))
    # Hashtag Web3 titles a listing "<position> at <company>", and gives the
    # position on its own too: the role, and the company on its own line.
    if (position := _text(lifted.get("position"))) and title.casefold().startswith(
            position.casefold()):
        title = position
    if not (external_id and url and title):
        log.warning("listing with no id, link or title, skipped: %s", str(fields)[:200])
        return None
    return Listing(
        id=external_id.strip(),
        title=title,
        url=url.strip(),
        company=have["company"] or _text(lifted.get("company")),
        location=have["location"] or _text(lifted.get("location")),
        salary=have["salary"] or _text(lifted.get("salary")),
        kind=have["type"] or _text(lifted.get("job type") or lifted.get("type")),
        tags=tuple(t for t in (have["category"] or _text(lifted.get("category")),) if t),
        body=body_text,
        at=when(fields.get("pubDate")),
        raw={k: v for k, v in fields.items() if k != "description"},
    )


def remoteok(body: bytes) -> Found:
    """Remote OK's API: a JSON array whose first element is its legal notice
    and the rest are listings."""
    data = _json(body)
    if not isinstance(data, list):
        raise BoardError(f"not a Remote OK answer: starts {_head(body)!r}", kind="notfeed")
    # The legal notice is an object too, with no id.
    return _each((job for job in data if not (isinstance(job, dict) and "legal" in job)),
                 _remoteok_job, "remoteok")


def _remoteok_job(job: object) -> Listing | None:
    if not isinstance(job, dict) or not job.get("id"):
        log.warning("Remote OK entry that is no listing, skipped: %s", str(job)[:200])
        return None
    title, url = _text(mend(str(job.get("position") or ""))), str(job.get("url") or "").strip()
    if not (title and url):
        log.warning("Remote OK listing with no title or link, skipped: %s", str(job)[:200])
        return None
    tags = job.get("tags")
    have = {"position": title, "company": _text(mend(str(job.get("company") or ""))),
            "location": _text(mend(str(job.get("location") or "")))}
    body_text, lifted = describe(unmark(mend(str(job.get("description") or ""))), have)
    return Listing(
        id=str(job["id"]).strip(),
        title=title,
        url=url,
        company=have["company"] or _text(lifted.get("company")),
        location=have["location"] or _text(lifted.get("location")),
        salary=_salary(job.get("salary_min"), job.get("salary_max")),
        kind=_text(lifted.get("job type") or lifted.get("type")),
        tags=tuple(_text(t) for t in tags if _text(t)) if isinstance(tags, list) else (),
        body=body_text,
        at=when(job.get("epoch")) or when(job.get("date")),
        raw={k: v for k, v in job.items() if k != "description"},
    )


def web3career(body: bytes) -> Found:
    """web3.career's API: a JSON array of two strings and the array of
    listings, as its documentation warns, in that order "for now" — so the
    listings are the first array inside, wherever it is."""
    data = _json(body)
    if not isinstance(data, list):
        raise BoardError(f"not a web3.career answer: starts {_head(body)!r}", kind="notfeed")
    jobs = next((part for part in data if isinstance(part, list)), None)
    if jobs is None:
        # The fallback its documentation allows for: the root is the listings.
        if not all(isinstance(part, dict) for part in data):
            raise BoardError(f"no listings in the answer: starts {_head(body)!r}", kind="notfeed")
        jobs = data
    return _each(jobs, _web3career_job, "web3career")


def _web3career_job(job: object) -> Listing | None:
    if not isinstance(job, dict):
        log.warning("web3.career entry that is no listing, skipped: %s", str(job)[:200])
        return None
    external_id, title = str(job.get("id") or "").strip(), _text(job.get("title"))
    # The apply URL is the link its terms ask for — that one, "not `url`" — and
    # left as it comes: the tracking in it is the board's, and adding to it is
    # against them. A listing without one has no link the card may carry.
    url = str(job.get("apply_url") or "").strip()
    if not (external_id and title and url):
        log.warning("web3.career listing with no id, title or apply_url, skipped: %s",
                    str({k: v for k, v in job.items() if k != "description"})[:200])
        return None
    location = _text(job.get("location"))
    if job.get("remote") is True and "remote" not in location.lower():
        location = f"{location} (remote)" if location else "Remote"
    tags = job.get("tags")
    have = {"position": title, "company": _text(job.get("company")), "location": location,
            "salary": _text(job.get("salary"))}
    body_text, lifted = describe(str(job.get("description") or ""), have)
    return Listing(
        id=external_id,
        title=title,
        url=url,
        company=have["company"] or _text(lifted.get("company")),
        location=location or _text(lifted.get("location")),
        salary=have["salary"] or _text(lifted.get("salary")),
        kind=_text(lifted.get("job type") or lifted.get("type")),
        tags=tuple(_text(t) for t in tags if _text(t)) if isinstance(tags, list) else (),
        body=body_text,
        at=when(job.get("postedAt") or job.get("date_epoch") or job.get("date")),
        raw={k: v for k, v in job.items() if k != "description"},
    )


READERS: dict[str, Callable[[bytes], Found]] = {
    "rss": rss,
    "remoteok": remoteok,
    "web3career": web3career,
}
# What a form adds to the URL on every read. The key, when a board takes one,
# goes as `token` (Board.token).
QUERY: dict[str, dict[str, str]] = {
    # The most it answers with; ~20 when it is not asked.
    "web3career": {"limit": "100"},
}


def _json(body: bytes) -> object:
    try:
        return json.loads(body)
    except ValueError as exc:
        raise BoardError(f"not JSON: starts {_head(body)!r}", kind="notfeed") from exc


def _head(body: bytes) -> str:
    return body[:120].decode("utf-8", "replace").strip()


def _salary(low: object, high: object) -> str:
    """Remote OK's range, a year in dollars. Zero on both ends is "not said"."""
    def number(value: object) -> int:
        try:
            return max(0, int(float(str(value))))
        except (TypeError, ValueError, OverflowError):
            return 0

    low_n, high_n = number(low), number(high)
    if not (low_n or high_n):
        return ""
    if low_n and high_n and low_n != high_n:
        return f"${low_n:,}–${high_n:,} a year"
    return f"${low_n or high_n:,} a year"


# --- the client ------------------------------------------------------------------

# The key's value in a URL, however it was encoded on the way there.
_TOKEN_PARAM = re.compile(r"([?&]token=)[^&#\s'\"<>]+", re.IGNORECASE)


def scrub(text: str, secret: str) -> str:
    """`text` with the key cut out: an error from aiohttp can carry the URL,
    and the key is in its query — percent-encoded there when it has a "+",
    a "/" or an "=" in it, which a plain replace would miss."""
    if secret:
        for form in {secret, quote(secret, safe=""), quote(secret), quote_plus(secret)}:
            text = text.replace(form, "***")
    return _TOKEN_PARAM.sub(r"\1***", text)


class Client:
    """One HTTP session for every board, used for the life of the source."""

    def __init__(self, *, retries: int = RETRIES) -> None:
        self._retries = max(0, retries)
        self._session: aiohttp.ClientSession | None = None
        # Every failed attempt by kind, retries included. The caller drains it.
        self.errors: Counter[str] = Counter()

    async def __aenter__(self) -> "Client":
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            # Who is asking, honestly: Hashtag Web3's terms forbid passing for
            # a browser, and every board can see it is a script anyway.
            headers={"User-Agent": USER_AGENT},
            # A host that reaches the internet through a proxy says so in
            # HTTPS_PROXY; one that does not has nothing there to read.
            trust_env=True,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def read(self, board: Board, *, token: str = "",
                   validators: tuple[str, str] = ("", "")) -> Answer:
        """The board's listings now, or None in their place when it says they
        have not changed since `validators` were taken."""
        reader = READERS[board.form]
        params = dict(QUERY.get(board.form, {}))
        if token:
            params["token"] = token
        headers = {}
        etag, modified = validators
        if etag:
            headers["If-None-Match"] = etag
        if modified:
            headers["If-Modified-Since"] = modified
        delay = RETRY_BASE
        last: BoardError | None = None
        attempt = 0
        for attempt in range(self._retries + 1):
            try:
                status, body, kept = await self._attempt(board, params, headers, token)
                if status == 304:
                    return Answer(None, validators)
                found = reader(body)
                return Answer(found, kept, getattr(found, "dropped", 0))
            except BoardError as exc:
                self.errors[exc.kind] += 1
                if isinstance(exc, BoardFatal):
                    raise
                last = exc
                # Spread a little, as Hashtag Web3's terms ask of a client
                # that backs off: never in step with every other one.
                wait = exc.retry_after or delay * random.uniform(0.8, 1.2)
                if attempt == self._retries or wait > RETRY_MAX:
                    break
                log.warning("%s: %s — retrying in %.0fs (%d/%d)",
                            board.key, exc, wait, attempt + 1, self._retries)
                await asyncio.sleep(wait)
                delay = min(delay * 2, RETRY_MAX)
        gave_up = BoardError(
            f"giving up after {attempt + 1} attempts: {last}",
            kind=last.kind if last else None, status=last.status if last else None,
        )
        gave_up.retry_after = last.retry_after if last else None
        raise gave_up

    async def _attempt(self, board: Board, params: dict[str, str], headers: dict[str, str],
                       token: str) -> tuple[int, bytes, tuple[str, str]]:
        if self._session is None:
            raise RuntimeError("use Client as an async context manager")
        try:
            # A board read with a key is not followed anywhere: web3.career
            # answers a key it refuses with a redirect to the page that sells
            # one, which followed is a 200 of HTML — a blip, retried for ever,
            # instead of the refusal it is.
            async with self._session.get(board.url, params=params, headers=headers,
                                         allow_redirects=not token) as resp:
                chunks, size = [], 0
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise BoardError(f"answer over {MAX_BYTES // 2**20} MB, not read",
                                         kind="notfeed", status=resp.status)
                    chunks.append(chunk)
                body = b"".join(chunks)
                self.raise_for_status(resp.status, resp.headers, body, token)
                kept = (resp.headers.get("ETag", ""), resp.headers.get("Last-Modified", ""))
                return resp.status, body, kept
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise BoardError(
                scrub(f"{type(exc).__name__}: {exc}", token),
                kind="timeout" if isinstance(exc, TimeoutError) else "net",
            ) from exc

    @staticmethod
    def raise_for_status(status: int, headers, body: bytes, token: str = "") -> None:
        if 300 <= status < 400 and status != 304:
            # Only a request that was told not to follow gets here.
            where = scrub(str(headers.get("Location") or "nowhere"), token)
            raise BoardFatal(f"HTTP {status}: sent to {where}", kind="redirect", status=status)
        if status < 400:
            return
        detail = scrub(body[:300].decode("utf-8", "replace").strip(), token)
        if headers.get("cf-mitigated") == "challenge":
            # Cloudflare asking for a browser, not the board turning the read
            # down: it comes and goes, and the board's own answer is behind it.
            raise BoardError(f"HTTP {status}: a Cloudflare browser check", kind="antibot",
                             status=status)
        # 429 is the rate limit, 5xx is the board having a moment and 408 is the
        # same request again in as many words. Every other 4xx — a feed that is
        # gone, a key refused — is not something the next try changes.
        if status in (408, 429) or status >= 500:
            kind = "timeout" if status == 408 else "429" if status == 429 else "5xx"
            exc = BoardError(f"HTTP {status}: {detail}", kind=kind, status=status)
            try:
                # Clamped at the bottom only: a negative header would turn the
                # backoff into a spin, and the top is not ours to shorten.
                exc.retry_after = max(0.0, float(headers.get("Retry-After") or ""))
            except ValueError:
                pass
            raise exc
        raise BoardFatal(f"HTTP {status}: {detail}", status=status)
