"""The capture format replay.py, eval.py and dump_all.py share: one JSON object
per line, and the posts it stands for.

Two shapes of row. A chat capture row — what `replay.py dump` and
`dump_all.py` write — carries `chat_id`, `chat`, `username`, `msg_id`,
`sender`, `date` and `text`; its context is rebuilt from the rows before it in
the same chat, the way the reader builds it live. A row that carries `source`,
`external_id` and `url` is already a normalised post, context and all, from
any platform (hnprobe.py, mailprobe.py -o, the eval sets). A row of
dump_all.py's journal.jsonl is one too: its post is under `post`, and is read
from there.

Any other key a row carries — `label`, `note`, `prod` — rides along in
`Post.raw`, which is the row itself.
"""

import dataclasses
import json
import sys
from collections import defaultdict, deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tgparser.core.config import cfg  # noqa: E402
from src.tgparser.core.models import Post  # noqa: E402
from src.tgparser.sources.mail import linkedin  # noqa: E402
from src.tgparser.sources.telegram import adapter as tg  # noqa: E402

# What a normalised row may carry. `raw` is the row itself.
_POST_FIELDS = frozenset(f.name for f in dataclasses.fields(Post)) - {"raw"}


def read(path: Path) -> list[dict]:
    return [flat(json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def flat(row: dict) -> dict:
    """A journal row with its post's fields lifted to the top, like any other
    normalised row, and the context stage 2 was shown, when it got that far;
    what became of it rides along beside them."""
    if isinstance(row.get("post"), dict):
        context = (row.get("stage2") or {}).get("context") or ()
        return {**row, **row["post"], "context": list(context)}
    return row


def posts(rows: list[dict]) -> list[Post]:
    """One post per row, in file order."""
    context: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=cfg.context_size + 1))
    out = []
    for row in rows:
        row = flat(row)
        if "source" in row and "external_id" not in row:
            # A letter of dump_all.py's mail.jsonl that made no post: its
            # verdict alone, nothing to read.
            continue
        if "source" in row:
            # Every field the row has, so a field the probes start writing is
            # read without a line here.
            data = {k: row[k] for k in _POST_FIELDS if k in row}
            data["external_id"] = str(data["external_id"])
            if "title_only" not in data:
                # A row written before posts said so: a LinkedIn alert's post
                # was only a title then too, and the pipeline now reads it so.
                source = str(data["source"])
                data["title_only"] = source == linkedin.SOURCE or source.startswith(
                    f"{linkedin.SOURCE}:")
            data["context"] = tuple(data.get("context") or ())
            out.append(Post(**data, raw=row))
            continue
        ctx = context[row["chat_id"]]
        out.append(Post(
            source=tg.source_key(row["chat_id"]),
            external_id=str(row["msg_id"]),
            text=row["text"],
            url=tg.link_for(row["chat_id"], row.get("username"), row["msg_id"]),
            author=row.get("sender"),
            # Captures made before the date was recorded score as "posted: unknown".
            created_at=row.get("date", 0),
            context=tuple(ctx),
            raw=row,
        ))
        ctx.append(row["text"])
    return out


def feed(row: dict) -> str:
    """What a summary groups a row under: its chat, or its source."""
    return row.get("chat") or row.get("source") or "?"
