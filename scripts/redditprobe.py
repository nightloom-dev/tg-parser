"""Read subreddits' newest page through Monid, as the bot would, and show it.

    uv run python scripts/redditprobe.py forhire              # one call, $0.0003
    uv run python scripts/redditprobe.py forhire hiring       # one call each
    uv run python scripts/redditprobe.py forhire --pages 2    # and the page after it
    uv run python scripts/redditprobe.py forhire --show       # plus every title
    uv run python scripts/redditprobe.py forhire -o r.jsonl   # and write the posts for replay:
    uv run python scripts/replay.py run r.jsonl

The same client the poller has, sources/reddit/monid.py, so it answers what a
new key has to be asked before it goes into the production .env: whether Monid
takes it, whether it may read the balance, how fresh the listing is, and what a
call costs. The key is MONID_API_KEY's and is never printed.

Every page is a paid call, and one that fails is asked for again by the next
route: no page is begun after MOST calls. The day's budget of the bot does not
count them. No database, no queue, no model: nothing is remembered
and nothing is sent.
"""

import argparse
import asyncio
import dataclasses
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tgparser.core import registry  # noqa: E402
from src.tgparser.sources.reddit import monid  # noqa: E402
from src.tgparser.sources.reddit.adapter import (  # noqa: E402
    _VALID_NAME,
    _subreddit_name,
    normalize,
)
from src.tgparser.sources.reddit.provider import NotFound, ProviderError, Stopped  # noqa: E402

# Calls after which a run asks for nothing more: about two cents.
MOST = 50


async def probe(subs: list[str], pages: int, show: bool, out: Path | None) -> int:
    failed, stopped = 0, False
    rows = []
    async with monid.Monid() as api:
        for sub in subs:
            cursor, seen = None, set()
            for number in range(1, pages + 1):
                if api.requests >= MOST:
                    print(f"== {api.requests} calls made: nothing more is asked")
                    stopped = True
                    break
                began, before = time.monotonic(), api.spent
                try:
                    page = await api.fetch_new([sub], cursor)
                except NotFound:
                    print(f"== r/{sub}, page {number}: nothing there")
                    failed += number == 1
                    break
                except ProviderError as exc:
                    print(f"== r/{sub}, page {number}: {exc.kind}: {exc}")
                    failed += 1
                    if isinstance(exc, Stopped):
                        print("   the poller would stop here until somebody mends it")
                        stopped = True
                    break
                took = time.monotonic() - began
                new = [item for item in page.rows if item["id"] not in seen]
                seen.update(item["id"] for item in new)
                times = [item["created_utc"] for item in page.rows]
                age = f"newest {registry.span(time.time() - max(times))} ago" if times else "empty"
                print(f"== r/{sub}, page {number}: {len(page.rows)} posts, {len(new)} of them new,"
                      f" {age}, {took:.1f}s, ${api.spent - before:.5f}"
                      + (f", by {page.cursor.partition(':')[0]}" if page.cursor else ""))
                for item in new:
                    if show:
                        print(f"   {item['id']:>9} {item['title'][:90]}"
                              + (" · hidden" if item["removed"] else ""))
                    if not item["removed"]:
                        post = dataclasses.asdict(normalize(item, sub))
                        rows.append({k: v for k, v in post.items() if k != "raw"})
                cursor = page.cursor
                if not cursor:
                    break
            if stopped:
                # What was paid for is still written out below.
                break
        print(f"\n{api.requests} calls, ${api.spent:.5f}"
              + (f", failures: {dict(api.errors)}" if api.errors else ""))
        try:
            print(f"balance ${await api.balance():.2f}")
        except ProviderError as exc:
            print(f"balance: {exc.kind}: {exc}")
    if out:
        with out.open("w", encoding="utf-8") as file:
            file.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        print(f"{len(rows)} posts written to {out}")
    return 1 if failed or stopped else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("subs", nargs="+", help="subreddits: forhire, r/forhire or a link")
    parser.add_argument("--pages", type=int, default=1, help="pages of each, a call a page")
    parser.add_argument("--show", action="store_true", help="print every title")
    parser.add_argument("-o", "--out", type=Path, help="write the posts as replay.py input")
    args = parser.parse_args()
    subs = list(dict.fromkeys(_subreddit_name(ref) for ref in args.subs))
    if bad := [sub for sub in subs if not _VALID_NAME.match(sub)]:
        print(f"not subreddit names: {', '.join(bad)}")
        return 2
    if args.pages < 1 or len(subs) * args.pages > MOST:
        print(f"{len(subs)} subreddits by {args.pages} pages: one to {MOST} calls a run")
        return 2
    if not monid.KEY:
        print("MONID_API_KEY is not set")
        return 2
    return asyncio.run(probe(subs, args.pages, args.show, args.out))


if __name__ == "__main__":
    sys.exit(main())
