"""Show what the hn source would read from the real threads, read-only.

    uv run python scripts/hnprobe.py                    # this month and the two before
    uv run python scripts/hnprobe.py -m 1 -t hiring     # this month's hiring thread only
    uv run python scripts/hnprobe.py --show             # plus the first line of every post
    uv run python scripts/hnprobe.py -o hn.jsonl        # and write the posts for replay:
    uv run python scripts/replay.py run hn.jsonl

Finds the threads exactly the way the adapter does — the same search, the same
title patterns from sources/hn/threads.py — reads every comment in them, and
runs each one through the adapter's own `normalize`. For every thread it prints
how many comments came back, how many are top-level posts the pipeline would be
handed, and how many were replies or taken down.

No database, no queue, no model: nothing is claimed and nothing is sent, so the
next real poll sees exactly what it would have. Needs no .env at all.
"""

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tgparser.sources.hn import adapter as hn  # noqa: E402
from src.tgparser.sources.hn.api import Algolia  # noqa: E402
from src.tgparser.sources.hn.threads import THREADS  # noqa: E402


async def probe(months: int, keys: list[str], show: bool, out: Path | None) -> int:
    threads = [thread for thread in THREADS if not keys or thread.key in keys]
    if unknown := set(keys) - {thread.key for thread in THREADS}:
        print(f"no such thread: {', '.join(sorted(unknown))};"
              f" known: {', '.join(t.key for t in THREADS)}")
        return 2
    since = int(time.time()) - months * 31 * 86400
    rows = []
    async with Algolia() as api:
        for thread in threads:
            stories = await api.stories(thread, since)
            if not stories:
                print(f"== {thread.key}: no thread in the last {months} month(s)\n")
            for story in stories:
                hits = await api.comments([story["id"]], story["created_at"] - 1)
                verdicts: Counter[str] = Counter()
                posts = []
                for hit in sorted(hits, key=lambda h: int(h.get("created_at_i") or 0)):
                    post = hn.normalize(hit, thread, story["title"])
                    if post is not None:
                        posts.append(post)
                        verdicts["post"] += 1
                    elif hit.get("parent_id") != hit.get("story_id"):
                        verdicts["reply"] += 1
                    else:
                        verdicts["removed"] += 1
                print(f"== {thread.key}: {story['title']}")
                print(f"   {hn.ITEM}{story['id']} by {story['author'] or '?'},"
                      f" {story['comments']} comments by Algolia's count")
                print(f"   fetched {len(hits)}: {verdicts['post']} posts,"
                      f" {verdicts['reply']} replies, {verdicts['removed']} taken down\n")
                for post in posts:
                    if show:
                        print(f"   {post.external_id:>9} {post.text.splitlines()[0][:110]}")
                    rows.append({
                        "source": post.source, "external_id": post.external_id,
                        "text": post.text, "url": post.url, "author": post.author,
                        "created_at": post.created_at, "context": list(post.context),
                    })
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
    ap.add_argument("-m", "--months", type=int, default=3, help="how far back, in months")
    ap.add_argument("-t", "--thread", action="append", default=[], dest="threads",
                    help="a key from sources/hn/threads.py; repeat for several")
    ap.add_argument("--show", action="store_true", help="print the first line of every post")
    ap.add_argument("-o", "--out", type=Path, help="write the posts as jsonl for replay.py")
    args = ap.parse_args()
    return asyncio.run(probe(max(1, args.months), args.threads, args.show, args.out))


if __name__ == "__main__":
    sys.exit(main())
