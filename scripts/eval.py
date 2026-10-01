"""How many real orders the two gates let through, measured on a labelled set.

    uv run python scripts/eval.py evals/hard_cases.jsonl
    uv run python scripts/eval.py set.jsonl --each-model --runs 3 -o report.json

Rows are scripts/capture.py's (a chat capture row, or a normalised post), plus:

  label   "order"      a post the bot must deliver, as a card of either tier
          "not_order"  nobody trying to get work done: chatter, news, a question
          a reason     one of stage 2's rejects ("vacancy", "digest", ...): work,
                       but not work the team takes. Not delivering it is what
                       counts; the reason given is reported beside it
  note    optional: why it is labelled so

Each stage is asked on its own, about every row, so a stage-1 miss does not
hide what stage 2 would have said: stage 1 in batches the size the bot sends
them, stage 2 one post at a time with its context, the way the pipeline does.
A post reaches a card only when both let it through, and that end-to-end
number is the one that counts. What stage 2's answer means — dropped,
delivered, empty — is read through pipeline.stage_2_outcome, so it is what the
bot itself would do with it.

Every model of a chain answers differently, and in production the chain picks
whichever is up. --each-model asks each link of MODEL_CHEAP and MODEL_SMART on
its own; --cheap and --smart point a run at another chain. --runs repeats the
run: a post that comes out differently between runs is flagged as flaky.

Nothing is written but the report: a scratch database in memory (EVAL_DB to
keep one), DRY_RUN on. Exit status 1 when end-to-end recall on the orders is
under --min-recall, so a prompt edit can be held to it.
"""

import argparse
import asyncio
import json
import logging
import os
import random
import sys
import time
from collections import Counter
from pathlib import Path

os.environ["DRY_RUN"] = "1"
os.environ["DB_PATH"] = os.environ.get("EVAL_DB") or ":memory:"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import capture  # noqa: E402
from src.tgparser.core import config, llm, notify, pipeline, store  # noqa: E402
from src.tgparser.core.config import cfg  # noqa: E402

log = logging.getLogger("eval")

LABELS = ("order", "not_order", *llm.REJECT_REASONS)
# Stage 2 calls at once. The bot runs five; a free model's rate limit is the
# usual ceiling here, and the chain goes round a model that says so anyway.
PARALLEL = 4


async def _alert(text: str) -> None:
    log.warning("alert: %s", text)


def _check(rows: list[dict]) -> None:
    bad = [i for i, row in enumerate(rows, 1) if row.get("label") not in LABELS]
    if bad:
        raise SystemExit(f"rows {bad[:10]} carry no label, or one not in {', '.join(LABELS)}")


async def _stage_1(posts, batch: int) -> list[dict]:
    """Stage 1's verdict on every post: passed, and the model that said so."""
    out = []
    for start in range(0, len(posts), batch):
        chunk = posts[start:start + batch]
        llm.last_answer.set(None)
        mask = await llm.classify([p.text for p in chunk])
        said = llm.last_answer.get() or {}
        for pos, keep in enumerate(mask):
            out.append({"passed": keep, "model": said.get("model"), "pos": pos,
                        "fallback": said.get("fallback")})
    return out


async def _stage_2(posts) -> list[dict]:
    slots = asyncio.Semaphore(PARALLEL)

    async def one(post) -> dict:
        async with slots:
            llm.last_answer.set(None)
            try:
                payload = await llm.parse(post.context, post.text, post.about)
            except Exception as exc:
                # Not a verdict, and not a "no" either: the pipeline would have
                # set it aside and asked again. Reported apart from the misses.
                return {"outcome": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}
            said = llm.last_answer.get() or {}
            outcome, reason = pipeline.stage_2_outcome(payload)
            return {
                "outcome": outcome, "reason": reason, "model": said.get("model"),
                "tier": (payload or {}).get("tier"),
                "evidence": (payload or {}).get("dev_evidence"),
                "title": (payload or {}).get("title"),
            }

    return await asyncio.gather(*(one(p) for p in posts))


async def _run(posts, stages: set[int], batch: int) -> list[dict]:
    first = await _stage_1(posts, batch) if 1 in stages else [None] * len(posts)
    second = await _stage_2(posts) if 2 in stages else [None] * len(posts)
    return [{"stage1": a, "stage2": b} for a, b in zip(first, second, strict=True)]


def _delivered(result: dict) -> bool | None:
    """Whether the bot would have sent a card: None when a stage gave no verdict."""
    a, b = result["stage1"], result["stage2"]
    if b is not None and b["outcome"] == "error":
        return None
    if a is not None and not a["passed"]:
        return False
    return b is None or b["outcome"] == "order"


def _summary(name: str, rows: list[dict], runs: list[list[dict]]) -> dict:
    """Recall and the rest over every run of one configuration."""
    stats = Counter()
    misses, flaky, wrong = [], [], []
    for i, row in enumerate(rows):
        results = [run[i] for run in runs]
        positive = row["label"] == "order"
        seen = [_delivered(r) for r in results]
        answered = [d for d in seen if d is not None]
        kind = "pos" if positive else "neg"
        stats[f"{kind}"] += len(results)
        stats[f"{kind}_errors"] += len(results) - len(answered)
        stats[f"{kind}_answered"] += len(answered)
        stats[f"{kind}_delivered"] += sum(answered)
        for r in results:
            if r["stage1"] is not None:
                stats[f"{kind}_s1"] += 1
                stats[f"{kind}_s1_passed"] += r["stage1"]["passed"]
            if r["stage2"] is not None and r["stage2"]["outcome"] != "error":
                stats[f"{kind}_s2"] += 1
                stats[f"{kind}_s2_passed"] += r["stage2"]["outcome"] == "order"
                if positive:
                    stats[f"tier_{r['stage2']['tier']}"] += r["stage2"]["outcome"] == "order"
        if len(set(answered)) > 1:
            flaky.append(i)
        if positive and answered and not all(answered):
            misses.append(i)
        if not positive and any(answered):
            wrong.append(i)
        if row["label"] in llm.REJECT_REASONS:
            for r in results:
                if r["stage2"] is not None and r["stage2"]["outcome"] != "error":
                    stats["reason_asked"] += 1
                    stats["reason_right"] += r["stage2"].get("reason") == row["label"]

    def pct(part: str, whole: str) -> str:
        return f"{stats[part]}/{stats[whole]}" + (
            f"  {100 * stats[part] / stats[whole]:.1f}%" if stats[whole] else "")

    print(f"\n=== {name} ===")
    if stats["pos"]:
        if stats["pos_s1"]:
            print(f"  orders through stage 1      {pct('pos_s1_passed', 'pos_s1')}")
        if stats["pos_s2"]:
            print(f"  orders through stage 2      {pct('pos_s2_passed', 'pos_s2')}"
                  f"   (tier a {stats['tier_a']}, b {stats['tier_b']})")
        print(f"  orders delivered, end to end {pct('pos_delivered', 'pos_answered')}")
    if stats["neg"]:
        print(f"  non-orders delivered        {pct('neg_delivered', 'neg_answered')}")
    if stats["reason_asked"]:
        print(f"  reject reason as labelled   {pct('reason_right', 'reason_asked')}")
    errors = stats["pos_errors"] + stats["neg_errors"]
    if errors:
        print(f"  no verdict (errors)         {errors}")
    for title, which in (("lost orders", misses), ("delivered non-orders", wrong),
                         ("flaky between runs", flaky)):
        if not which:
            continue
        print(f"  {title}:")
        for i in which:
            print(f"    {_line(rows[i], [run[i] for run in runs])}")
    recall = stats["pos_delivered"] / stats["pos_answered"] if stats["pos_answered"] else None
    return {"name": name, "stats": dict(stats), "recall": recall,
            "misses": misses, "wrong": wrong, "flaky": flaky}


def _line(row: dict, results: list[dict]) -> str:
    first = " ".join(row["text"].split())[:70]
    why = []
    for r in results:
        a, b = r["stage1"], r["stage2"]
        if a is not None and not a["passed"]:
            why.append(f"s1 no ({a['model']}, #{a['pos']})")
        elif b is not None:
            mark = b["outcome"] + (f":{b['reason']}" if b.get("reason") else "")
            why.append(f"s2 {mark} ({b.get('model') or b.get('error', '')})")
    return f"[{row['label']}] {first} — {'; '.join(why)}"


async def _evaluate(configs, posts, stages: set[int], args) -> list[list[list[dict]]]:
    """Every run of every configuration: [config][run][row]."""
    out = []
    for name, cheap, smart in configs:
        cfg.model_cheap, cfg.model_smart = cheap, smart
        runs = []
        for n in range(args.runs):
            started = time.monotonic()
            runs.append(await _run(posts, stages, args.batch))
            log.warning("%s: run %d/%d in %.0fs", name, n + 1, args.runs,
                        time.monotonic() - started)
        out.append(runs)
    return out


def _configs(args) -> list[tuple[str, str, str]]:
    """(name, cheap chain, smart chain) for every configuration to run."""
    cheap, smart = args.cheap or cfg.model_cheap, args.smart or cfg.model_smart
    if not args.each_model:
        return [(f"stage 1 {cheap} · stage 2 {smart}", cheap, smart)]
    out = []
    first, second = config.links(cheap), config.links(smart)
    for i in range(max(len(first), len(second))):
        a, b = first[min(i, len(first) - 1)], second[min(i, len(second) - 1)]
        out.append((f"stage 1 {a} · stage 2 {b}", str(a), str(b)))
    return out


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)-7s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", type=Path, nargs="+", help="labelled sets, jsonl")
    ap.add_argument("--stage", choices=("1", "2", "both"), default="both")
    ap.add_argument("--batch", type=int, default=cfg.classify_batch,
                    help=f"stage-1 batch size (default {cfg.classify_batch}, as the bot sends)")
    ap.add_argument("--shuffle", type=int, metavar="SEED",
                    help="shuffle the rows before batching, to see whether position moves a verdict")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--cheap", help="stage-1 chain instead of MODEL_CHEAP")
    ap.add_argument("--smart", help="stage-2 chain instead of MODEL_SMART")
    ap.add_argument("--each-model", action="store_true",
                    help="every link of each chain on its own: the n-th of stage 1 with the"
                         " n-th of stage 2, the last one carrying a shorter chain")
    ap.add_argument("--min-recall", type=float, default=0.0,
                    help="exit 1 when end-to-end recall on the orders is under this, 0..1")
    ap.add_argument("-o", "--out", type=Path, help="write the full report as JSON")
    args = ap.parse_args()

    rows = [row for path in args.path for row in capture.read(path)]
    _check(rows)
    if args.shuffle is not None:
        random.Random(args.shuffle).shuffle(rows)
    # Rebuilt after the shuffle on purpose: a chat row's context is the rows
    # before it in the order they are read, and a shuffled capture is no chat.
    posts = capture.posts(rows)
    stages = {1, 2} if args.stage == "both" else {int(args.stage)}
    configs = _configs(args)
    for name, cheap, smart in configs:
        for var, spec, stage in (("MODEL_CHEAP", cheap, 1), ("MODEL_SMART", smart, 2)):
            if stage in stages:
                config._check_chain(var, spec)

    store.connect()
    notify.alert = _alert
    labels = Counter(row["label"] for row in rows)
    print(f"{len(rows)} labelled posts: " + ", ".join(f"{k} {n}" for k, n in labels.most_common())
          + f" · prompts classify {llm.PROMPTS['classify']}, parse {llm.PROMPTS['parse']}")

    report = {"made_at": int(time.time()), "prompts": llm.PROMPTS, "rows": rows,
              "configs": []}
    worst = None
    # One event loop for all of it: the SDK's clients are cached per provider
    # and hold connections that belong to the loop they were opened in.
    every = asyncio.run(_evaluate(configs, posts, stages, args))
    for (name, _, _), runs in zip(configs, every, strict=True):
        summary = _summary(name, rows, runs)
        summary["runs"] = runs
        report["configs"].append(summary)
        if summary["recall"] is not None:
            worst = summary["recall"] if worst is None else min(worst, summary["recall"])
    if args.out:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\nreport written to {args.out}")
    if worst is not None and worst < args.min_recall:
        print(f"\nrecall {worst:.3f} is under --min-recall {args.min_recall}")
        sys.exit(1)


if __name__ == "__main__":
    main()

