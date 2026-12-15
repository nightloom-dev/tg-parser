"""How many real orders the two gates let through, measured on a labelled set.

    uv run python scripts/eval.py evals/hard_cases.jsonl
    uv run python scripts/eval.py set.jsonl --each-model --runs 3 -o report.json

Rows are scripts/capture.py's — a chat capture row, a normalised post, or a
row of dump_all.py's journal.jsonl — plus:

  label   "order"      a post the bot must deliver, as a clean order's card
          "vacancy"    a post the bot must deliver as a vacancy's card, one
                       that is only a title (a LinkedIn listing) too
          "not_order"  nobody trying to get work done: chatter, news, a question
          "doubtful"   an offer of work with nothing to quote but its role,
                       which stage 2 leaves in tier B: stored and sent to
                       nobody, so the run expects no card
          a reason     one of stage 2's rejects ("not_niche", "digest", ...):
                       work, but not work anybody's feed should carry. Turned
                       away, so the run expects no card
  accept  optional: other reasons that count as right for a reason label, where
          the prompt's own order of reasons makes either defensible
  niche   optional, on an order or a vacancy: the catalog key of its niche
          ("dev", "design", "three_d", ...), or a list of them for work in two. A
          card counts as rightly filed when stage 2 put it in every one of
          them; another niche besides is no fault, unless it is in not_in
  not_in  optional, beside a niche: the catalog keys it must not be filed
          under, where a model is known to reach for them ("dev" for a render
          made in Blender). A card filed under one of them is filed wrong,
          and is listed apart: it reaches readers it is not for
  only_from
          optional, on an order or a vacancy: the regions (facts.REGIONS) the
          post takes performers from, [] for one anyone may take. Read right
          when stage 2's is exactly that. A misreading that keeps the card
          from users it was for — a region where [] was labelled, or fewer
          than labelled — is counted and listed apart: that is a lost
          order; one wider than labelled only sends a card too many
  note    optional: why it is labelled so

A row without a label is context only: a chat capture labelled here and there
keeps the conversation around the labelled messages, the way stage 2 reads it.

Each stage is asked on its own, about every labelled row, so a stage-1 miss
does not hide what stage 2 would have said: stage 1 in batches the size the
bot sends them, stage 2 one post at a time with its context, the way the
pipeline does. A post reaches a card only when both let it through, and that
end-to-end number is the one that counts. What stage 2's answer means —
dropped or delivered — is read through pipeline.stage_2_outcome, so it is what
the bot itself would do with it.

No verdict is kept apart from a "no": a call that errs, times out (--deadline)
or finds the model down, and a stage-1 batch the model never answered and the
bot would have passed through whole. Neither says anything about the prompt,
and both are counted and shown.

Every model of a chain answers differently, and in production the chain picks
whichever is up. --each-model asks each link of MODEL_CHEAP and MODEL_SMART on
its own; --cheap and --smart point a run at another chain. --runs repeats the
run: a post that comes out differently between runs is flagged as flaky.
--shuffle reorders the stage-1 batches, each post keeping its own context.

Nothing is written but the report: a scratch database in memory (EVAL_DB to
keep one), DRY_RUN on. With --min-recall, exit status 1 when the recall on the
orders — end to end, or of the one stage run — is under it, or could not be
measured at all.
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
from src.tgparser.core import config, facts, llm, niches, notify, pipeline, store  # noqa: E402
from src.tgparser.core.config import cfg  # noqa: E402

log = logging.getLogger("eval")

LABELS = ("order", "vacancy", "not_order", "doubtful", *llm.REJECT_REASONS)
# Stage 2 calls at once. The bot runs five; a free model's rate limit is the
# usual ceiling here, and the chain goes round a model that says so anyway.
PARALLEL = 4


async def _alert(text: str) -> None:
    log.warning("alert: %s", text)


def _labelled(rows: list[dict]) -> list[int]:
    """The rows to measure. A row without a label is context only."""
    bad = [i for i, row in enumerate(rows, 1) if "label" in row and row["label"] not in LABELS]
    if bad:
        raise SystemExit(f"rows {bad[:10]} carry a label not in {', '.join(LABELS)}")
    bad = [i for i, row in enumerate(rows, 1) if "niche" in row and (
        not _wanted(row.get("label", "")) or not _niches(row)
        or not set(_niches(row)) <= set(niches.NICHES))]
    if bad:
        raise SystemExit(f"rows {bad[:10]} carry a niche that is not a catalog key "
                         f"({', '.join(niches.NICHES)}), or on a post that is not wanted")
    bad = [i for i, row in enumerate(rows, 1) if "not_in" in row and (
        not _niches(row) or not isinstance(row["not_in"], list) or not row["not_in"]
        or not set(row["not_in"]) <= set(niches.NICHES)
        or set(row["not_in"]) & set(_niches(row)))]
    if bad:
        raise SystemExit(f"rows {bad[:10]} carry a not_in that is not a list of catalog "
                         "keys apart from its niche, or one with no niche beside it")
    bad = [i for i, row in enumerate(rows, 1) if "only_from" in row and (
        not _wanted(row.get("label", "")) or not isinstance(row["only_from"], list)
        or not set(row["only_from"]) <= set(facts.REGIONS))]
    if bad:
        raise SystemExit(f"rows {bad[:10]} carry an only_from that is not a list of regions "
                         f"({', '.join(facts.REGIONS)}), or on a post that is not wanted")
    measured = [i for i, row in enumerate(rows) if "label" in row]
    if not measured:
        raise SystemExit("no row carries a label: nothing to measure")
    return measured


def _niches(row: dict) -> tuple[str, ...]:
    """The niches a row is labelled with: one key or a list of them."""
    niche = row.get("niche") or ()
    return (niche,) if isinstance(niche, str) else tuple(niche)


def _wanted(label: str) -> bool:
    """Whether the bot should deliver a post labelled so: an order or a
    vacancy, each as a card of its own kind. Every reason is turned away."""
    return label in ("order", "vacancy")


async def _stage_1(posts, batch: int, deadline: float) -> list[dict]:
    """Stage 1's verdict on every post: passed (None for no verdict), and the
    model that said so."""
    out = []
    for start in range(0, len(posts), batch):
        chunk = posts[start:start + batch]
        llm.last_answer.set(None)
        try:
            mask = await asyncio.wait_for(llm.classify([p.text for p in chunk]), deadline)
        except Exception as exc:
            # The model down (Stalled) or too slow: no verdict on the batch.
            out += [{"passed": None, "error": f"{type(exc).__name__}: {exc}"[:300]}
                    for _ in chunk]
            continue
        said = llm.last_answer.get() or {}
        if said.get("fallback"):
            # The bot would pass this batch through whole; the model said nothing.
            out += [{"passed": None, "fallback": True, "error": said["fallback"]}
                    for _ in chunk]
            continue
        out += [{"passed": keep, "model": said.get("model"), "pos": pos}
                for pos, keep in enumerate(mask)]
    return out


async def _stage_2(posts, deadline: float) -> list[dict]:
    slots = asyncio.Semaphore(PARALLEL)

    async def one(post) -> dict:
        async with slots:
            llm.last_answer.set(None)
            try:
                payload = await asyncio.wait_for(
                    llm.parse(post.context, post.text, post.about, title_only=post.title_only),
                    deadline)
            except Exception as exc:
                # Not a verdict, and not a "no" either: the pipeline would have
                # set it aside and asked again. Reported apart from the misses.
                return {"outcome": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}
            said = llm.last_answer.get() or {}
            outcome, reason = pipeline.stage_2_outcome(payload)
            return {
                "outcome": outcome, "reason": reason, "model": said.get("model"),
                "reject": (payload or {}).get("reject"),
                "section": (payload or {}).get("section"),
                "tier": (payload or {}).get("tier"),
                "evidence": (payload or {}).get("evidence"),
                "niches": sorted((payload or {}).get("niches") or {}),
                "only_from": list((payload or {}).get("only_from") or ()),
                "title": (payload or {}).get("title"),
            }

    return await asyncio.gather(*(one(p) for p in posts))


async def _run(posts, stages: set[int], args) -> list[dict]:
    first = await _stage_1(posts, args.batch, args.deadline) if 1 in stages else [None] * len(posts)
    second = await _stage_2(posts, args.deadline) if 2 in stages else [None] * len(posts)
    return [{"stage1": a, "stage2": b} for a, b in zip(first, second, strict=True)]


def _delivered(result: dict, label: str) -> bool | None:
    """Whether the bot would have sent a card: None when a stage it needed
    gave no verdict. A stage-1 "no" settles it whatever stage 2 did: the bot
    never asks stage 2 about that post.

    A post that should get a card gets the right kind: an order read as a
    vacancy is a vacancy's card, which is not what anyone reading orders is
    after, and the other way round. A doubtful card (tier B) is stored and
    sent to nobody, so it is no delivery, of an order or of anything else.
    A post that should get none got one whatever the feed."""
    a, b = result["stage1"], result["stage2"]
    if a is not None:
        if a["passed"] is False:
            return False
        if a["passed"] is None:
            return None
    if b is not None:
        if b["outcome"] == "error":
            return None
        if b["outcome"] != "order" or b["tier"] in pipeline.UNSENT_TIERS:
            return False
        return not _wanted(label) or (b["tier"] == "v") == (label == "vacancy")
    return True


def _summary(name: str, rows: list[dict], posts, runs: list[list[dict]],
             stages: set[int]) -> dict:
    """Recall and the rest over every run of one configuration."""
    stats = Counter()
    misses, flaky, wrong, regions, hidden, misfiled = [], [], [], [], [], []
    for i, row in enumerate(rows):
        results = [run[i] for run in runs]
        positive = _wanted(row["label"])
        seen = [_delivered(r, row["label"]) for r in results]
        answered = [d for d in seen if d is not None]
        kind = "pos" if positive else "neg"
        stats[kind] += len(results)
        stats[f"{kind}_answered"] += len(answered)
        stats[f"{kind}_delivered"] += sum(answered)
        for r in results:
            a, b = r["stage1"], r["stage2"]
            if a is not None:
                if a["passed"] is None:
                    stats["s1_fallback" if a.get("fallback") else "s1_error"] += 1
                else:
                    stats[f"{kind}_s1"] += 1
                    stats[f"{kind}_s1_passed"] += a["passed"]
            if b is not None:
                if b["outcome"] == "error":
                    stats["s2_error"] += 1
                else:
                    stats[f"{kind}_s2"] += 1
                    stats[f"{kind}_s2_passed"] += b["outcome"] == "order"
                    if positive and b["outcome"] == "order":
                        stats[f"tier_{b['tier']}"] += 1
                    if _niches(row) and b["outcome"] == "order":
                        got = set(b.get("niches") or ())
                        stats["niche_asked"] += 1
                        stats["niche_right"] += set(_niches(row)) <= got \
                            and not got & set(row.get("not_in", ()))
                        if got & set(row.get("not_in", ())) and i not in misfiled:
                            misfiled.append(i)
                    if "only_from" in row and b["outcome"] == "order":
                        stats["only_asked"] += 1
                        got, label = set(b.get("only_from") or ()), set(row["only_from"])
                        stats["only_right"] += got == label
                        # Somebody the post was for lives outside what was read.
                        hides = bool(got) and (not label or not label <= got)
                        stats["only_hides"] += hides
                        which = hidden if hides else regions
                        if got != label and i not in which:
                            which.append(i)
                    if row["label"] in llm.REJECT_REASONS:
                        stats["reason_asked"] += 1
                        stats["reason_right"] += b.get("reject") in (
                            row["label"], *row.get("accept", ()))
        if len(set(answered)) > 1:
            flaky.append(i)
        if positive and answered and not all(answered):
            misses.append(i)
        if not positive and any(answered):
            wrong.append(i)

    def pct(part: str, whole: str) -> str:
        return f"{stats[part]}/{stats[whole]}" + (
            f"  {100 * stats[part] / stats[whole]:.1f}%" if stats[whole] else "")

    print(f"\n=== {name} ===")
    if stats["pos"]:
        if stats["pos_s1"]:
            print(f"  orders through stage 1       {pct('pos_s1_passed', 'pos_s1')}")
        if stats["pos_s2"]:
            print(f"  orders through stage 2       {pct('pos_s2_passed', 'pos_s2')}"
                  f"   (tier a {stats['tier_a']}, b {stats['tier_b']}, v {stats['tier_v']})")
        if stages == {1, 2}:
            print(f"  orders delivered, end to end {pct('pos_delivered', 'pos_answered')}")
    if stats["neg"]:
        print(f"  non-orders let through       {pct('neg_delivered', 'neg_answered')}")
    if stats["reason_asked"]:
        print(f"  reject reason as labelled    {pct('reason_right', 'reason_asked')}")
    if stats["niche_asked"]:
        print(f"  niche as labelled            {pct('niche_right', 'niche_asked')}")
    if stats["only_asked"]:
        print(f"  only_from as labelled        {pct('only_right', 'only_asked')}")
        print(f"  only_from keeping a card     {pct('only_hides', 'only_asked')}"
              "   (from users it was for: a lost order)")
    for key, what in (("s1_fallback", "stage 1 never answered, the bot would pass it through"),
                      ("s1_error", "stage 1 down or too slow"),
                      ("s2_error", "stage 2 gave no verdict")):
        if stats[key]:
            print(f"  no verdict: {what}: {stats[key]}")
    for title, which in (("lost orders", misses), ("non-orders let through", wrong),
                         ("only_from keeping a card from users it was for", hidden),
                         ("filed under a niche it is not in", misfiled),
                         ("only_from misread, wider", regions), ("flaky between runs", flaky)):
        if not which:
            continue
        print(f"  {title}:")
        for i in which:
            print(f"    {_line(rows[i], [run[i] for run in runs])}")
    recall = stats["pos_delivered"] / stats["pos_answered"] if stats["pos_answered"] else None
    return {"name": name, "stats": dict(stats), "recall": recall,
            "misses": misses, "wrong": wrong, "regions": regions, "hidden": hidden,
            "misfiled": misfiled,
            "flaky": flaky}


def _line(row: dict, results: list[dict]) -> str:
    first = " ".join(row["text"].split())[:70]
    why = []
    for r in results:
        a, b = r["stage1"], r["stage2"]
        if a is not None and a["passed"] is not True:
            why.append(f"s1 no ({a['model']}, #{a['pos']})" if a["passed"] is False
                       else f"s1 no verdict ({a['error'][:60]})")
        elif b is not None:
            mark = b["outcome"] + (f":{b['reason']}" if b.get("reason") else "") + (
                f" [{','.join(b['niches'])}]" if b.get("niches") else "") + (
                f" only:{','.join(b['only_from'])}" if b.get("only_from") else "")
            why.append(f"s2 {mark} ({b.get('model') or b.get('error', '')[:60]})")
    labelled = f" (only_from {','.join(row['only_from']) or '[]'})" if "only_from" in row else ""
    return f"[{row['label']}]{labelled} {first} — {'; '.join(why)}"


async def _evaluate(configs, posts, stages: set[int], args) -> list[list[list[dict]]]:
    """Every run of every configuration: [config][run][row]."""
    out = []
    for name, cheap, smart in configs:
        cfg.model_cheap, cfg.model_smart = cheap, smart
        runs = []
        for n in range(args.runs):
            started = time.monotonic()
            runs.append(await _run(posts, stages, args))
            log.warning("%s: run %d/%d in %.0fs", name, n + 1, args.runs,
                        time.monotonic() - started)
        out.append(runs)
    return out


def _configs(args, stages: set[int]) -> list[tuple[str, str, str]]:
    """(name, cheap chain, smart chain) for every configuration to run. A
    stage that is not run is not named, and --each-model walks only the
    chains of the stages that are."""
    cheap, smart = args.cheap or cfg.model_cheap, args.smart or cfg.model_smart
    first, second = config.links(cheap), config.links(smart)
    if not args.each_model:
        named = [f"stage 1 {cheap}"] * (1 in stages) + [f"stage 2 {smart}"] * (2 in stages)
        return [(" · ".join(named), cheap, smart)]
    if stages == {1}:
        return [(f"stage 1 {a}", str(a), smart) for a in first]
    if stages == {2}:
        return [(f"stage 2 {b}", cheap, str(b)) for b in second]
    out = []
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
                    help="shuffle the posts before batching, to see whether position moves a verdict")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--cheap", help="stage-1 chain instead of MODEL_CHEAP")
    ap.add_argument("--smart", help="stage-2 chain instead of MODEL_SMART")
    ap.add_argument("--each-model", action="store_true",
                    help="every link of each chain on its own: the n-th of stage 1 with the"
                         " n-th of stage 2, the last one carrying a shorter chain")
    ap.add_argument("--deadline", type=float, default=300,
                    help="seconds one call may take before it counts as no verdict (default"
                         " 300); the bot waits out an outage, a run should not")
    ap.add_argument("--min-recall", type=float, default=0.0,
                    help="exit 1 when recall on the orders is under this, 0..1")
    ap.add_argument("-o", "--out", type=Path, help="write the full report as JSON")
    args = ap.parse_args()
    if args.batch < 1 or args.runs < 1 or args.deadline <= 0:
        ap.error("--batch and --runs take 1 or more, --deadline a positive number of seconds")

    every = [row for path in args.path for row in capture.read(path)]
    # Context first, over every row in file order: a labelled message is read
    # with the conversation around it, labelled or not, and keeps it whatever
    # --shuffle does to the batches.
    every_post = capture.posts(every)
    pairs = [(every[i], every_post[i]) for i in _labelled(every)]
    if args.shuffle is not None:
        random.Random(args.shuffle).shuffle(pairs)
    rows, posts = [row for row, _ in pairs], [post for _, post in pairs]
    stages = {1, 2} if args.stage == "both" else {int(args.stage)}
    configs = _configs(args, stages)
    for _, cheap, smart in configs:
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
    worst, unmeasured = None, False
    # One event loop for all of it: the SDK's clients are cached per provider
    # and hold connections that belong to the loop they were opened in.
    every_run = asyncio.run(_evaluate(configs, posts, stages, args))
    for (name, _, _), runs in zip(configs, every_run, strict=True):
        summary = _summary(name, rows, posts, runs, stages)
        summary["runs"] = runs
        report["configs"].append(summary)
        if summary["recall"] is None:
            unmeasured = True
        else:
            worst = summary["recall"] if worst is None else min(worst, summary["recall"])
    if args.out:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\nreport written to {args.out}")
    if args.min_recall:
        if unmeasured:
            print("\nrecall could not be measured: no order got a verdict in some configuration")
            sys.exit(1)
        if worst < args.min_recall:
            print(f"\nrecall {worst:.3f} is under --min-recall {args.min_recall}")
            sys.exit(1)


if __name__ == "__main__":
    main()
