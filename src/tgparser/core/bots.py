"""How likely the author of a post is a bot, in per cent.

Chats are full of accounts that post orders nobody will pay for: to collect
replies, to sell a course, to move people into another chat. No one sign gives
them away, so each has a weight and the weights are summed: a logistic
regression over 155 authors of two weeks' orders, told apart by hand on
26.12.2026. Left out one at a time, 28 of the 34 bots came out at 50% or more
and so did 2 of the 120 people; one was a program by the platform's own word.
The card says «вероятность», and the number is no more than that: an account
that posts by timer for a real company looks the same from here.
"""

import math
import re
from collections import Counter
from collections.abc import Iterable

from .models import Post

# The log-odds of a bot with no sign at all (4%), and what each sign adds.
_BASE = -3.1
WEIGHTS = {
    "nameless": 3.7,  # Post.account: no public name to write to
    "hidden": 3.0,    # the post opens with characters nobody can see
    "copies": 2.3,    # another account posted these words; for each, up to two
    "busy": 2.3,      # BUSY posts or more in the journal
    "new": 1.5,       # Post.account: one of the platform's newest accounts
    "repeats": 1.4,   # one text REPEATS times or more
}
REPEATS, BUSY = 3, 5
# The share of words two posts have in common that makes one a copy, and the
# fewest words that can be told from a phrase anybody uses.
_ALIKE, _WORDS = 0.5, 8
# What a filter by words is dodged with: zero-width characters, joiners, a BOM.
_HIDDEN = re.compile("[\u200b-\u200f\u2060-\u2064\ufeff]")
_WORD = re.compile(r"\w+")


def _stems(text: str) -> frozenset[str]:
    return frozenset(w[:5] for w in _WORD.findall(text.lower()) if len(w) > 3)


def judge(post: Post, posts: Iterable[tuple[str | None, str]]) -> dict | None:
    """{"chance": per cent, "signs": [what gave it away]} for the author of
    `post`, or None where the platform says nothing of its accounts. `posts`
    are (author_id, text) of what the journal has of theirs, this one
    included, and of what others wrote (store.posts_near)."""
    if post.account is None:
        return None
    if "program" in post.account:
        return {"chance": 99, "signs": ["program"]}
    own: Counter[str] = Counter()
    words, copied = _stems(post.text), set()
    for who, text in posts:
        if who == post.author_id:
            own[" ".join(_WORD.findall(text.lower()))] += 1
        elif len(words) >= _WORDS and who not in copied:
            theirs = _stems(text)
            if len(words & theirs) >= _ALIKE * len(words | theirs):
                copied.add(who)
    times = {
        "nameless": "nameless" in post.account,
        "hidden": _HIDDEN.match(post.text) is not None,
        "copies": min(len(copied), 2),
        "busy": own.total() >= BUSY,
        "new": "new" in post.account,
        "repeats": max(own.values(), default=0) >= REPEATS,
    }
    odds = _BASE + sum(WEIGHTS[sign] * n for sign, n in times.items())
    # To the nearest five: the fit is no finer than that.
    chance = 5 * round(20 / (1 + math.exp(-odds)))
    return {"chance": min(max(chance, 5), 95), "signs": [s for s, n in times.items() if n]}
