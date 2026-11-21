"""Recognising the same order twice.

Three signals, cheapest first, none of them aware of where a post came from:
the exact hash of the message as posted, a stemmed word overlap that throws out
the obviously unrelated, and only then a character-by-character ratio. And
what keeps apart two orders the signals cannot: two authors of the same words,
two clients, two sums, two employers (`apart`).

Moved out of the pipeline unchanged — the thresholds in the configuration were
fitted to exactly these functions over Russian text, so the arithmetic here is
the last thing that should drift.
"""

import hashlib
import re
from difflib import SequenceMatcher

from . import store
from .config import cfg

_JUNK = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"\w+", re.UNICODE)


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


def _two(a: object, b: object) -> bool:
    """Whether two names, both given, cannot be one: neither's words hold all
    of the other's. "Acme" and "Acme Inc.", "@kate" and "t.me/kate" may be one
    name written two ways; "@kate" and "@ivan", "Acme" and "Initech" are two."""
    x, y = (frozenset(_WORD.findall(str(v or "").lower())) for v in (a, b))
    return bool(x and y) and not (x <= y or y <= x)


def apart(client: str | None, facts: dict, row) -> bool:
    """Whether what the retelling leaves out tells two orders apart that read
    alike: two clients, two sums, two employers.

    Stage 2 retells every order in one shape, what to do and what to hand
    over, and none of these is in it: two clients asking for a logo on the
    same day read as one repost, and the second order reached nobody. Each
    fact counts only when both orders name it, since a repost that leaves out
    the budget is still the repost. `row` is a stored order as
    store.recent_orders reads it.
    """
    pay = facts.get("budget_usd")
    return (_two(client, row["client"])
            or _two(facts.get("company"), row["company"])
            or (pay is not None and row["pay"] is not None and pay != row["pay"]))


def find_duplicate(norm: str, text_hash: str = "", client: str | None = None) -> int | None:
    """The order this one repeats, or None. See match()."""
    found = match(norm, text_hash, client)
    return found[0] if found else None


def match(norm: str, text_hash: str = "", client: str | None = None,
          tiers: tuple[str, ...] | None = None, facts: dict | None = None
          ) -> tuple[int, str, float] | None:
    """The order this one repeats, how it was told — `hash` or `fuzzy` — and,
    for a fuzzy one, the ratio it cleared; None when it repeats nothing. The
    journal keeps the last two, so a wrong fold can be told from a right one.

    Cheapest signal first:
      1. the message hash — an exact repost, whatever the parse made of it,
         unless two people of one platform wrote it; over DEDUP_HASH_WINDOW,
         a week, since a daily bump of the same words is the same order;
      2. stemmed word overlap, which is what actually rejects an unrelated order.
         SequenceMatcher's own quick_ratio cannot: it compares character counts,
         and two unrelated Russian texts of similar length score around 0.7 on
         that alone. Word overlap puts them under 0.3 and a real repost over 0.5;
      3. what the retelling leaves out (apart): two clients, two sums, two
         employers are two orders however alike they read;
      4. the character ratio, at a lower bar when both orders name the same
         client. One person reposting their own task, reworded, is the common
         repost — between two chats the text is usually copy-pasted instead.

    ponytail: still a linear scan, now over a day's orders rather than half an
    hour's, capped by DEDUP_SCAN. Swap in embeddings + a vector index only if the
    window has to grow past that.

    `tiers` are the tiers of the orders it may repeat (pipeline.FOLDS_INTO):
    a vacancy repeats only a vacancy, a clean order only a clean order, whose
    card went out. None compares with every tier. `facts` is the new order's
    payload: its author, its pay and its company.
    """
    facts = facts or {}
    author = (facts.get("author") or {}).get("key")
    hit = store.order_by_hash(text_hash, cfg.dedup_hash_window, tiers, author) \
        if text_hash else None
    if hit is not None:
        return hit, "hash", 1.0
    who = client_key(client)
    marks = shingles(norm)
    # b is what SequenceMatcher indexes; set_seq1 per row reuses that index.
    matcher = SequenceMatcher(None, b=norm)
    for row in store.recent_orders(cfg.dedup_window, cfg.dedup_scan, tiers):
        if overlap(marks, shingles(row["norm"])) < cfg.dedup_overlap:
            continue
        if apart(who, facts, row):
            continue
        floor = cfg.dedup_ratio_client if who and who == row["client"] else cfg.dedup_ratio
        matcher.set_seq1(row["norm"])
        if matcher.real_quick_ratio() < floor:
            continue
        if (ratio := matcher.ratio()) >= floor:
            return int(row["id"]), "fuzzy", round(ratio, 3)
    return None
