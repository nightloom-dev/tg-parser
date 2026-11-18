"""Logging setup, in one place because both the service and the replay harness
want the same format.

On top of stdout there is a ring buffer, so the bot can answer "what did reddit
say in the last hour" without anybody opening ssh. Logger names are already laid
out per service — `tgparser.sources.reddit.adapter`, `tgparser.core.pipeline` —
so the name doubles as the filter key and nothing had to be renamed for it.

The house format, so that /logs reads the same whichever source wrote the line:

  * **The logger name is the prefix.** Both the stdout format and `tail()` print
    it, so a message that opens with "reddit:" says it twice and costs a phone
    screen the part that mattered. Never repeat the source name in the message.
  * **One summary line per cycle, with counts** — `5 new of 100 fetched`, not a
    line per item. A hot loop logged per message is a log nobody reads, and 300
    lines of it is the whole buffer. Log the cycle only when something came in;
    "the source is alive but quiet" is what /status answers, not the log.
  * **A line per delivered order.** Rare, and the one thing worth finding later.
  * **INFO is what happened, WARNING is what to change.** A warning names the
    setting, the feed or the command that fixes it — a warning nobody can act on
    is an INFO line that cries wolf.
  * **Never the payload.** Tokens, sessions, cookies and whole letters stay out;
    an id, a title and a count are enough to find the thing itself elsewhere.
"""

import html
import logging
import time
from collections import deque

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

# Roughly the last hour of a quiet deployment, and a few minutes of a loud one.
# Memory, not disk: journald still has the whole thing, this is only the tail
# somebody asks the bot for.
BUFFER_SIZE = 300
BUFFER: deque[tuple[float, str, str, str]] = deque(maxlen=BUFFER_SIZE)


def _line(record: logging.LogRecord) -> str:
    """The message, and the exception boiled down to one line.

    A traceback is dozens of lines and would push the rest of the buffer out
    for nothing: by the time the operator needs frames they are reading
    journald anyway, and what the bot has to answer is *which* error it was.
    """
    try:
        text = record.getMessage()
    except Exception:  # a bad format string must not break logging itself
        text = str(record.msg)
    text = text.split("\n", 1)[0]
    if record.exc_info and record.exc_info[1] is not None:
        exc = record.exc_info[1]
        text += f" | {type(exc).__name__}: {exc}"
    return text[:400]


class _Ring(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        BUFFER.append((record.created, record.levelname, record.name, _line(record)))


def tail(service: str = "", limit: int = 30) -> list[str]:
    """The last `limit` buffered lines, optionally for one service.

    `service` matches anywhere in the logger name, so `reddit` covers both the
    adapter and its feed client, and `mail` covers the whole package.
    """
    rows = [r for r in BUFFER if not service or service.lower() in r[2].lower()]
    return [
        f"{time.strftime('%H:%M:%S', time.localtime(at))} {level[:4]} "
        f"{name.removeprefix('tgparser.')}: {text}"
        for at, level, name, text in rows[-limit:]
    ]


def services() -> list[str]:
    """Which services have said anything at all, for the command's own help.

    A source is named by its package — `sources.reddit.arctic` is reddit — and
    everything else by its module, so `pipeline` and `llm` are separate keys
    rather than one indistinguishable `core`.
    """
    out = set()
    for _, _, name, _ in BUFFER:
        parts = name.removeprefix("tgparser.").split(".")
        out.add(parts[1] if parts[0] == "sources" and len(parts) > 1 else parts[-1])
    return sorted(out)


# What one <pre> may carry, under Telegram's 4096 with room for a header. The
# block has to be bounded here and not by the caller's clip: to the clip this is
# a single line, and a <pre> cut through its own closing tag is a message
# Telegram refuses outright — thirty ordinary error lines already go over.
BLOCK_BUDGET = 3800


def as_block(lines: list[str], budget: int = BLOCK_BUDGET) -> str:
    """The tail as Telegram sees it: one escaped, monospaced block.

    The oldest lines go until the rest fits. One line can never overflow on its
    own: _line caps at 400 characters and escaping can at most sextuple them.
    """
    body = html.escape("\n".join(lines))
    while len(lines) > 1 and len(body) > budget:
        lines = lines[1:]
        body = html.escape("\n".join(lines))
    return "<pre>" + body + "</pre>"


def setup(level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format=FORMAT)
    root = logging.getLogger()
    if not any(isinstance(h, _Ring) for h in root.handlers):
        root.addHandler(_Ring())
