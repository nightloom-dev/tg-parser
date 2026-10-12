"""Recognising the same order twice.

Three signals, cheapest first, none of them aware of where a post came from:
the exact hash of the message as posted, a stemmed word overlap that throws out
the obviously unrelated, and only then a character-by-character ratio. Then two
that are about the author: one account posting its own post again, as a bare
Reddit crosspost or with a line changed.

Moved out of the pipeline unchanged — the thresholds in the configuration were
fitted to exactly these functions over Russian text, so the arithmetic here is
the last thing that should drift.
"""

import hashlib
import json
import re
from difflib import SequenceMatcher

from . import store
from .config import cfg

_JUNK = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"\w+", re.UNICODE)
_LINK = re.compile(r"https?://\S+")
_SCHEME = re.compile(r"^https?://(?:www\.)?", re.IGNORECASE)
# What a post that is an order gives to be reached by: a handle, a link, an
# address, a phone written with its country code or as a Russian one from 8.
_CONTACT = re.compile(r"@\w{3,}|https?://|\bt\.me/|[\w.+-]+@[\w-]+\.\w+|\+\d[\d\s()-]{9,}\d"
                      r"|\b8\s?\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}\b")
# A date or a time: a repost bumped the next day changes it, and is the post
# it was.
_WHEN = re.compile(r"\b\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\b|\b\d{1,2}:\d{2}\b")
# One number written in groups of three: "15 000", "1,500", "1.500".
_GROUPED = re.compile(r"(?<=\d)[\s,.](?=\d{3}(?!\d))")
# Thousands written short: "110k", "200к", "200 тыс".
_THOUSANDS = re.compile(r"(\d+(?:[.,]\d+)?)(?:\s?тыс\.?|[kк])(?!\w)", re.IGNORECASE)
# The tags a Reddit title opens with: "[Hiring]", "[HIRING][Remote]", "(Paid)".
_TAGS = re.compile(r"^\s*(?:\[[^\]]*\]\s*|\([^)]*\)\s*)+")

# Fewer words than this and no contact: a bare title, see faceless().
_SHORT = 12
# The same author's post again: both at least this long, so a short template
# whose one line changes is never "the same text", and at least this alike.
_NEAR_LENGTH = 300
_NEAR_RATIO = 0.9


def normalize(payload: dict) -> str:
    """Fingerprint text for fuzzy matching. Built from parsed fields rather than
    raw message text: reposts are reworded, but their extracted fields are not."""
    parts = [
        # `role` is what stage 2 called it before it named the task instead.
        str(payload.get("title") or payload.get("role") or ""),
        " ".join(payload.get("stack") or []),
        str(payload.get("description") or ""),
    ]
    text = _JUNK.sub(" ", " ".join(parts).lower())
    return _SPACE.sub(" ", text).strip()[:400]


def fingerprint(text: str) -> str:
    """Hash of the message as posted, not of what the model made of it.

    This is the one the deleted-and-reposted case needs: the text comes back
    word for word under a new message id, so `seen` does not recognise it and
    the parsed fields are re-derived from scratch. Only word characters are
    hashed, so an added emoji, a swapped dash or re-flowed whitespace still
    lands on the same value.
    """
    words = " ".join(_WORD.findall(text.lower()))
    return hashlib.blake2s(words.encode(), digest_size=16).hexdigest() if words else ""


# Characters of a word kept for the overlap prefilter. Enough to tell two words
# apart, short enough that a Russian case ending does not make one word into two:
# "магазина" and "магазину" have to land on the same token.
_STEM = 5


def shingles(norm: str) -> frozenset[str]:
    """Stemmed word set of a fingerprint — the cheap half of the fuzzy match."""
    return frozenset(word[:_STEM] for word in norm.split() if len(word) > 3)


def overlap(a: frozenset[str], b: frozenset[str]) -> float:
    """Containment rather than Jaccard: a repost that drops half the description
    is still the same order, and containment does not punish it for being short."""
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def client_key(client: str | None) -> str | None:
    """`@Name`, `Name ` and `name` are one person as far as dedup is concerned."""
    who = str(client or "").strip().lstrip("@").lower()
    return who or None


def faceless(text: str) -> bool:
    """A short post that names no way to reach anybody: a bare title. Two people
    post the same "[Hiring] Backend Engineer" for two different jobs, so its
    words alone do not say whose it is. A short order forwarded into another
    chat names its client, and is still the same order whoever forwarded it."""
    return len(_WORD.findall(text)) < _SHORT and not _CONTACT.search(text)


def bare(text: str) -> bool:
    """One line at most: a Reddit post that is only its title, as a crosspost
    made with Reddit's own button arrives."""
    return sum(1 for line in text.splitlines() if _WORD.search(line)) <= 1


def title(text: str) -> str:
    """A Reddit post's title, its tags left out and its words alone."""
    first = next((line for line in text.splitlines() if _WORD.search(line)), "")
    return " ".join(_WORD.findall(_TAGS.sub("", first).lower()))


def links(text: str) -> frozenset[str]:
    """The links a post gives, as one address each: the scheme, a `www.`, an
    escape, a tracking tag, an anchor and the bracket, quote or dot the link
    is closed with do not make a link another one. The rest of a query string
    does: an exchange's projects differ in their `?id=` alone."""
    found = set()
    for link in _LINK.findall(text):
        link = _SCHEME.sub("", link.replace("\\", "").rstrip(".,;:!?)]}>»\"'*"))
        path, _, query = link.partition("#")[0].partition("?")
        query = "&".join(p for p in query.split("&") if p and not p.lower().startswith("utm_"))
        found.add((path.rstrip("/") + ("?" + query if query else "")).lower())
    return frozenset(found)


def _numbered(text: str) -> list[str]:
    """A post's words with each number written one way, and no dates or times."""
    text = _GROUPED.sub("", _WHEN.sub(" ", text.lower()))
    text = _THOUSANDS.sub(lambda m: str(round(float(m[1].replace(",", ".")) * 1000)), text)
    return _WORD.findall(text)


def renumbered(a: str, b: str) -> bool:
    """A number in one post stands where the other has a different one: a
    salary, a budget, years of experience. A repost adds a number or drops
    one, or writes it another way ("15 000 ₽", "15000 руб", "15k"); two roles
    on one template change one."""
    one, two = _numbered(a), _numbered(b)
    for op, i1, i2, j1, j2 in SequenceMatcher(None, one, two, autojunk=False).get_opcodes():
        if op != "replace":
            continue
        mine = {w for w in one[i1:i2] if w.isdigit()}
        theirs = {w for w in two[j1:j2] if w.isdigit()}
        if mine and theirs and mine != theirs:
            return True
    return False


def apart(text: str, theirs: str, stack: list | None, their_stack: list | None) -> bool:
    """Two posts that say they are two orders, however alike the rest: a number
    one has where the other has another (a budget, a salary, years), links to
    two different places, or two stacks with nothing in common. A template a
    client, a recruiter or an exchange's feed fills in twice reads alike, and
    these are what its blanks are filled with."""
    mine_links, their_links = links(text), links(theirs)
    if mine_links and their_links and not mine_links & their_links:
        return True
    mine_stack = {str(s).lower() for s in stack or []}
    their_stack = {str(s).lower() for s in their_stack or []}
    if mine_stack and their_stack and not mine_stack & their_stack:
        return True
    return renumbered(text, theirs)


def by_hash(text_hash: str, vacancy: bool | None = None, text: str = "",
            author: str | None = None, feed: str = "") -> int | None:
    """The order this exact message already made, if any. A faceless one is
    the same message only from the same author — or, where nobody is named,
    as in a channel's own posts, from the same feed."""
    if not text_hash:
        return None
    if text and faceless(text):
        if author is not None:
            return store.order_by_hash(text_hash, cfg.dedup_window, vacancy, author=author)
        if feed:
            return store.order_by_hash(text_hash, cfg.dedup_window, vacancy, feed=feed)
        return None
    return store.order_by_hash(text_hash, cfg.dedup_window, vacancy)


def find_duplicate(norm: str, text_hash: str = "", client: str | None = None) -> int | None:
    """The order this one repeats, or None. See match()."""
    found = match(norm, text_hash, client)
    return found[0] if found else None


def match(norm: str, text_hash: str = "", client: str | None = None,
          vacancy: bool | None = None, *, text: str = "", author: str | None = None,
          feed: str = "", stack: list | None = None) -> tuple[int, str, float] | None:
    """The order this one repeats, how it was told — `hash`, `fuzzy`, `title`
    or `text` — and the ratio it cleared; None when it repeats nothing. The
    journal keeps the last two, so a wrong fold can be told from a right one.
    `text`, `author` (Post.author_key), `feed` (Post.source) and `stack` are
    the post's own: without them only the first three passes run, and no guard.

    Cheapest signal first:
      1. the message hash — an exact repost, whatever the parse made of it;
      2. stemmed word overlap, which is what actually rejects an unrelated order.
         SequenceMatcher's own quick_ratio cannot: it compares character counts,
         and two unrelated Russian texts of similar length score around 0.7 on
         that alone. Word overlap puts them under 0.3 and a real repost over 0.5;
      3. the character ratio, at a lower bar when both orders name the same
         client. One person reposting their own task, reworded, is the common
         repost — between two chats the text is usually copy-pasted instead.
         Not where the posts say they are two orders (vetoed());
      4. the same author's own post again (same_author()).

    ponytail: still a linear scan, now over a day's orders rather than half an
    hour's, capped by DEDUP_SCAN. Swap in embeddings + a vector index only if the
    window has to grow past that.

    `vacancy` keeps to one side of the vacancies' feed (store._side): a vacancy
    repeats only a vacancy, an order only an order. None compares with both.
    """
    hit = by_hash(text_hash, vacancy, text, author, feed)
    if hit is not None:
        return hit, "hash", 1.0
    who = client_key(client)
    # What stage 2 makes of a bare title is the title: two people's are as
    # alike as their hashes, and are kept to the same rule.
    alone = bool(text) and faceless(text)
    marks = shingles(norm)
    # b is what SequenceMatcher indexes; set_seq1 per row reuses that index.
    matcher = SequenceMatcher(None, b=norm)
    for row in store.recent_orders(cfg.dedup_window, cfg.dedup_scan, vacancy):
        if alone and not (row["author"] == author if author else
                          row["author"] is None and row["feed"] == feed):
            continue
        if overlap(marks, shingles(row["norm"])) < cfg.dedup_overlap:
            continue
        floor = cfg.dedup_ratio_client if who and who == row["client"] else cfg.dedup_ratio
        matcher.set_seq1(row["norm"])
        if matcher.real_quick_ratio() < floor:
            continue
        if (ratio := matcher.ratio()) >= floor and not (text and vetoed(int(row["id"]), text,
                                                                        stack)):
            return int(row["id"]), "fuzzy", round(ratio, 3)
    return same_author(text, author, vacancy, norm, stack) if text and author else None


def vetoed(order_id: int, text: str, stack: list | None) -> bool:
    """Two orders whose retellings read alike to the ratio, told apart by the
    posts (apart())."""
    row = store.get_order(order_id)
    theirs = (row["text"] or "") if row else ""
    return bool(theirs) and apart(text, theirs, stack, json.loads(row["payload"]).get("stack"))


def same_author(text: str, author: str, vacancy: bool | None, norm: str = "",
                stack: list | None = None) -> tuple[int, str, float] | None:
    """The order this author posted that this post repeats, as only its own
    author repeats a post. Two ways, newest order first:

      `title` — on Reddit, a crosspost made with Reddit's button that arrives
        with no body, only its title, next to the post with one. Same title,
        its tags aside. A bare copy after the post goes with the post whatever
        side stage 2 put it on: a title alone reads as a vacancy as often as
        not. A post that two cards would take goes to neither.
      `text` — the same author's post again with a line changed, or under
        another title: both long, alike word for word at _NEAR_RATIO or more,
        no link of one missing from the other, no number replaced. Reddit's
        title is left out of the likeness, since that is what a crosspost
        changes, and kept for the guards: a salary in the title is the role.
        The two parses have to share some words (`norm`, as the fuzzy pass
        asks), and the posts must not be apart(): one group bot's orders under
        one long footer are alike by the footer, and one recruiter's two roles
        by the template.

    By the account, never by `client` or a display name: two channels' own
    posts have no author, and a recruiter's posts name somebody else."""
    reddit = author.startswith("reddit:")
    mine_bare, mine_title = bare(text), title(text) if reddit else ""
    marks = shingles(norm)
    titled: list[int] = []
    for row in store.recent_by_author(author, cfg.dedup_window):
        theirs = row["text"] or ""
        their_side = bool(row["vacancy"])
        if mine_title and mine_title == title(theirs) and (mine_bare or bare(theirs)):
            # Into the post with a body, from either side; otherwise on one side.
            if (mine_bare and not bare(theirs)) or vacancy is None or vacancy == their_side:
                titled.append(int(row["id"]))
            continue
        if vacancy is not None and vacancy != their_side:
            continue
        if marks and row["norm"] and overlap(marks, shingles(row["norm"])) < cfg.dedup_overlap:
            continue
        if apart(text, theirs, stack, json.loads(row["stack"] or "null")):
            continue
        if (ratio := near_copy(text, theirs, reddit)) is not None:
            return int(row["id"]), "text", round(ratio, 3)
    return (titled[0], "title", 1.0) if len(titled) == 1 else None


def near_copy(a: str, b: str, reddit: bool = False) -> float | None:
    """How alike two posts by one author are, if they are one post: see
    same_author(). None when they are not."""
    if min(len(a), len(b)) < _NEAR_LENGTH:
        return None
    if (one := links(a)) and (two := links(b)) and one != two:
        return None
    if reddit:
        a, b = a.partition("\n")[2], b.partition("\n")[2]
    if renumbered(a, b):
        return None
    words = [" ".join(_WORD.findall(x.lower()))[:2000].split() for x in (a, b)]
    ratio = SequenceMatcher(None, *words, autojunk=False).ratio()
    return ratio if ratio >= _NEAR_RATIO else None
