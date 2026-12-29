"""What the listing poller asks of whoever reads Reddit for it.

poller.py knows this much and nothing else about where the posts come from: a
page of a subreddit's newest posts, a cursor for the next one, and how a
request can fail. Another provider is another module with these names in it,
and the poller, the tables and the bot stay as they are.

A row is spelled the way arctic.row spells one — `id`, `title`, `body`,
`created_utc`, `author`, `permalink`, `subreddit`, `removed` — since both
readers hand it to the same adapter.normalize.
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Protocol, Self


@dataclass(frozen=True)
class Page:
    """One page of a listing, newest first, and the cursor of the next one:
    None when this one is the last."""

    rows: list[dict] = field(default_factory=list)
    cursor: str | None = None


class ProviderError(RuntimeError):
    """The request failed, for a reason that may clear by itself.

    `kind` is what went wrong in one word, which is what the statistics file
    it under; `status` is the HTTP status when there was one, and
    `retry_after` how long the provider asked to be left alone, when it said.
    """

    kind = "error"

    def __init__(self, message: str = "", *, kind: str | None = None,
                 status: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        if kind:
            self.kind = kind
        self.status = status
        self.retry_after = retry_after


class NotFound(ProviderError):
    """No such subreddit as far as the provider can see: private, banned,
    deleted, never there. One answer is not proof: the poller counts them."""

    kind = "missing"


class Stopped(ProviderError):
    """Nothing more is read until a person does something: the balance is
    spent, the key is refused, a limit of the workspace is reached, the price
    went up. Asking again costs money or changes nothing. The poller does ask
    again, now and then, after a `price` or `retired`: those have passed by
    themselves, and a call refused for them is free.

    `kind` is `balance`, `key`, `blocked`, `price` or `retired`; the message
    is the provider's own reason, for the alert.
    """

    kind = "stopped"


class Provider(Protocol):
    """A paid reader of Reddit. Owns its HTTP session and the pace of its
    requests; the caller drains the counters."""

    #: Failed attempts by kind, and every paid request sent.
    errors: Counter[str]
    requests: int
    #: Dollars the requests since the last drain cost.
    spent: float
    #: Lines for the admins about something that did not stop the reading.
    notes: list[str]

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, *exc: object) -> None: ...

    async def fetch_new(self, subs: list[str], cursor: str | None = None) -> Page:
        """The newest posts of `subs`, newest first; the page after the one
        that gave `cursor`, when there is one."""

    async def balance(self) -> float:
        """Dollars left."""

    def owed(self) -> float:
        """Seconds left of a wait the provider named, 0 when there is none."""
