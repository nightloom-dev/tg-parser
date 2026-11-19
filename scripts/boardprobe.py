"""Show what the boards source would read from the real job boards, read-only.

    uv run python scripts/boardprobe.py                   # every board that can be read
    uv run python scripts/boardprobe.py -b remotive       # one board; repeat for several
    uv run python scripts/boardprobe.py --show            # plus the first line of every listing
    uv run python scripts/boardprobe.py -o boards.jsonl   # and write the posts for replay:
    uv run python scripts/replay.py run boards.jsonl

Reads each board exactly the way the adapter does — the same client, the same
reader from sources/boards/feeds.py — and runs every listing through the
adapter's own `normalize`. For every board it prints how many listings came
back, how many carry a date and a description, and the span of their dates.

No database, no queue, no model: nothing is remembered and nothing is sent, so
the next real read sees exactly what it would have — but a probe is a request
like the bot's own, and Remotive's four reads a day include it: `-b` reads one
board. A board that takes a key (web3.career) is read only with its key in the
environment, as the adapter reads it; the key is never printed.
"""

import argparse
import asyncio
import dataclasses
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tgparser.sources.boards import adapter as boards  # noqa: E402
from src.tgparser.sources.boards.boards import BOARDS  # noqa: E402
from src.tgparser.sources.boards.feeds import BoardError, Client  # noqa: E402


def _day(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M") if at else "—"


async def probe(keys: list[str], show: bool, out: Path | None) -> int:
    if unknown := set(keys) - {board.key for board in BOARDS}:
        print(f"no such board: {', '.join(sorted(unknown))};"
              f" known: {', '.join(board.key for board in BOARDS)}")
        return 2
    rows = []
    now = int(time.time())
    async with Client(retries=0) as client:
        for board in BOARDS:
            if keys and board.key not in keys:
                continue
            token = boards.TOKENS.get(board.key, "")
            if board.token and not token:
                print(f"== {board.key}: skipped, {board.token} is not set\n")
                continue
            try:
                answer = await client.read(board, token=token)
            except BoardError as exc:
                print(f"== {board.key}: {exc.kind}: {exc}\n")
                continue
            listings = answer.listings or []
            dated = sorted(listing.at for listing in listings if listing.at)
            posts = [boards.normalize(board, listing, now) for listing in listings]
            print(f"== {board.key}: {board.label}, {board.url}")
            print(f"   {len(listings)} listings: {len(dated)} dated"
                  f" ({_day(dated[0]) if dated else '—'} … {_day(dated[-1]) if dated else '—'}),"
                  f" {sum(1 for p in posts if p.title_only)} with no description"
                  + (f", {answer.dropped} entries read as no listing" if answer.dropped else "")
                  + "\n")
            for post in posts:
                if show:
                    first = post.text.splitlines()[0][:90]
                    print(f"   {post.external_id[-28:]:>28} {first}"
                          + (" · " + post.author if post.author else ""))
                rows.append({k: v for k, v in dataclasses.asdict(post).items() if k != "raw"})
            if show and posts:
                print()
    if out is not None:
        with out.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"wrote {len(rows)} posts to {out}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("-b", "--board", action="append", default=[], dest="boards",
                    help="a key from sources/boards/boards.py; repeat for several")
    ap.add_argument("--show", action="store_true", help="print the first line of every listing")
    ap.add_argument("-o", "--out", type=Path, help="write the posts as jsonl for replay.py")
    args = ap.parse_args()
    return asyncio.run(probe(args.boards, args.show, args.out))


if __name__ == "__main__":
    sys.exit(main())
