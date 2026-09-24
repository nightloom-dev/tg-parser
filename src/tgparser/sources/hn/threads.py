"""Which Hacker News threads this source knows how to find.

Every one of them is monthly: a new story each month under the same title,
found by searching for it rather than named by id, because next month's id does
not exist yet. `HN_THREADS` picks which of them are read. Adding one is an entry
below and its key there — nothing else in the adapter names any of them, and a
check in the self-test holds it to that.
"""

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Thread:
    #: The feed is `hn:<key>` and HN_THREADS names it by this. Never renamed:
    #: a new key is a new feed, and its statistics start over from nothing.
    key: str
    #: Short and readable, for /list, /status and /stats.
    label: str
    #: What a story's title has to match. The final word on whether a story is
    #: this thread: the search below only narrows what is asked for, and a
    #: full-text query also finds every post *about* the thread.
    title: str
    #: The account that posts it, when one account always does. Searched by
    #: the `author_<name>` tag, which is exact.
    author: str = ""
    #: Full-text search, for a thread whoever may post. One of the two is needed.
    query: str = ""

    def matches(self, title: str) -> bool:
        # `re` keeps its own cache of compiled patterns, so this is not
        # recompiled per call; validate() compiles each once at startup.
        return re.search(self.title, title) is not None


THREADS = (
    # Posted by the whoishiring account on the first weekday of the month,
    # ~15:00 UTC. Mostly full-time roles, which both model stages already turn
    # away; the contract and part-time ones are why it is read.
    Thread(
        key="hiring",
        label="Who is hiring?",
        title=r"^Ask HN: Who is hiring\? \(\w+ \d{4}\)$",
        author="whoishiring",
    ),
    # whoishiring posted this one too until October 2025. Since then it is
    # whoever gets there first — jon_north most months, two people in September
    # 2026 — so it is found by its title, never by who wrote it. The month is
    # optional because November 2025's, the first one somebody else posted, had
    # none. Anchored at both ends, which is what keeps "Ask HN: 'Freelancer?
    # Seeking freelancer?' threads gone?" and its like out.
    Thread(
        key="freelancer",
        label="Freelancer? Seeking freelancer?",
        title=r"^Ask HN: Freelancer\? Seeking freelancer\?(?: \(\w+ \d{4}\))?$",
        query='"Freelancer? Seeking freelancer?"',
    ),
)
