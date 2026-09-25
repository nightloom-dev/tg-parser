"""The one shape every source produces and the whole pipeline consumes.

A source adapter's only job is to turn whatever its platform returns into this,
so nothing downstream — the filter, dedup, the store, delivery — ever learns
which platform a post came from.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Post:
    """One message from one feed, normalised.

    `source` identifies the feed, not the platform: "telegram:-1001234567890",
    "reddit:forhire". Two reasons it is that fine-grained rather than a bare
    "telegram" — it keeps the per-feed statistics that decide whether a chat is
    worth monitoring, and `(source, external_id)` then reproduces exactly the
    claim key the Telegram-only version used, so no message is replayed on the
    first run after the migration. The platform, when anything needs it, is
    `source.split(":", 1)[0]`.
    """

    source: str
    # Whatever the platform calls this post, unique within `source`. A string
    # even when the platform's own id is numeric: Reddit's is not.
    external_id: str
    text: str
    url: str
    author: str | None = None
    created_at: int = 0
    # Posts that came before this one in the same feed, oldest first. Stage 2
    # reads them, so this is core's business and not the adapter's private
    # state; a platform with no conversational context leaves it empty.
    context: tuple[str, ...] = ()
    # Where it was posted, in a line: a hiring thread's title, a forum board.
    # Stage 2 reads it as the setting and never as the message — unlike the
    # context, a quote from it is no evidence of an order, or every post from
    # a board named "n8n Jobs" would carry one.
    about: str = ""
    # The platform's own payload, for debugging and for anything an adapter
    # wants to keep. Nothing in core reads it.
    raw: dict = field(default_factory=dict)

    @property
    def platform(self) -> str:
        return self.source.split(":", 1)[0]
