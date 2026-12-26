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
    # Who wrote it, as the platform tells people apart: Telegram's numeric
    # sender id, which survives a rename and a new display name; the handle
    # where that is the id, as on Reddit. What a block is keyed by (see
    # author_key) — `author` is what the card shows, and it is no key: two
    # Telegram users can share a display name, and a bot changes its own.
    # None where nobody can be told apart, and then the card has no «Блок».
    author_id: str | None = None
    # Only a title, a company and a place, as a job alert lists a job: what the
    # work is about is behind the link, which the source does not read. The
    # source says so, since only it knows; what such a post is worth is the
    # pipeline's call (pipeline.stage_2_outcome).
    title_only: bool = False
    # The feed lists jobs and nothing else, as LinkedIn does: whatever stage 2
    # makes of a title that says contract, the post is a vacancy. The source
    # says so, since only it knows; the pipeline holds the answer to it.
    vacancy: bool = False
    # What the platform says of the author's account, for bots.judge: "program"
    # when it calls the account a bot itself, "nameless" when there is no
    # public name to write to, "new" for one of its newest accounts. None from
    # a platform that says none of it, and then the card guesses at nothing;
    # () is an account with nothing to note.
    account: tuple[str, ...] | None = None

    @property
    def platform(self) -> str:
        return self.source.split(":", 1)[0]

    @property
    def author_key(self) -> str | None:
        """`<platform>:<author_id>`: one author across every feed of a platform —
        a bot spamming twenty chats is one block, not twenty."""
        return f"{self.platform}:{self.author_id}" if self.author_id else None
