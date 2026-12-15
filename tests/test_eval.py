"""scripts/eval.py and the labelled set it measures the gates on.

Run through test_pipeline.py at the repo root. No provider is asked: these
checks only load the set the way a run would, and read answers the way a run
does, so a set that no longer loads is found here rather than by the first run
after a prompt edit.
"""

import contextlib
import importlib.util
import io
import os
import pathlib
import sys

from src.tgparser.core import llm, niches, notify

ROOT = pathlib.Path(__file__).parent.parent
HARD = ROOT / "evals" / "hard_cases.jsonl"


@contextlib.contextmanager
def _eval_module(script: str = "eval"):
    """scripts/eval.py — or another script of the folder — as a module, its
    import side effects undone: it sets DRY_RUN and DB_PATH for itself (and
    replay.py JOURNAL_DAYS, and the hooks to the bot), and imports capture
    from its own folder."""
    saved_env = {k: os.environ.get(k) for k in ("DRY_RUN", "DB_PATH", "JOURNAL_DAYS")}
    saved_hooks = notify.deliver, notify.alert
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location(
            f"{script}_script", ROOT / "scripts" / f"{script}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        notify.deliver, notify.alert = saved_hooks
        sys.path.remove(str(ROOT / "scripts"))
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _rows() -> list[dict]:
    with _eval_module() as ev:
        return ev.capture.read(HARD)


def test_the_eval_set_loads_as_a_run_would():
    """Every row of the hard cases carries a label the run knows, every
    `accept` is a reason stage 2 can give, and the posts build."""
    with _eval_module() as ev:
        rows = ev.capture.read(HARD)
        posts = ev.capture.posts(rows)
        measured = ev._labelled(rows)
    assert len(measured) == len(rows) == len(posts), "every row of the seed is labelled"
    labels = {row["label"] for row in rows}
    assert {"order", "vacancy", "not_order"} <= labels, labels
    assert labels - {"order", "vacancy", "not_order", "doubtful"} <= set(llm.REJECT_REASONS), labels
    for row in rows:
        assert set(row.get("accept", ())) <= set(llm.REJECT_REASONS), row
    assert "not_dev" not in labels, "the old name of not_niche"


def test_a_dumped_letter_that_made_no_post_is_skipped():
    """dump_all.py's mail.jsonl has a row for every letter that made no post:
    its verdict alone, with the feed's source and no external_id. replay.py
    and eval.py read the file whole, and that row must not stop them."""
    with _eval_module() as ev:
        posts = ev.capture.posts([
            {"uid": 7, "verdict": "li_empty", "source": "mail:li", "prod": "headers"},
            {"source": "mail:li", "external_id": 4490000001, "title_only": True,
             "url": "https://www.linkedin.com/jobs/view/4490000001/",
             "text": "AI Engineer\nAcme\nPrague"},
        ])
    assert [p.external_id for p in posts] == ["4490000001"]


def test_a_replay_of_a_dumped_mail_file_names_its_posts_to_the_end():
    """replay.py ends on a line per post, after every post is replayed. A
    letter of dump_all.py's mail.jsonl that made no post has no text to name:
    read as a post there, it stopped a week's replay at that last step."""
    with _eval_module("replay") as replay, \
            contextlib.redirect_stdout(io.StringIO()) as out:
        replay._verdicts([
            {"uid": 7, "verdict": "li_empty", "source": "mail:li", "prod": "headers"},
            {"source": "mail:li", "external_id": 4490000001, "title_only": True,
             "url": "https://www.linkedin.com/jobs/view/4490000001/",
             "text": "AI Engineer\nAcme\nPrague"},
        ])
    assert "AI Engineer" in out.getvalue()


def _cyrillic(text: str) -> bool:
    return any("а" <= ch.lower() <= "я" or ch in "ёЁ" for ch in text)


def test_the_eval_set_reads_every_niche_in_both_sections():
    """Every niche has an order and a vacancy in the set, design and video
    each in Russian and in English, and the work no feed carries — SMM,
    copywriting, a designer's or an editor's self-promo, a course, unpaid work —
    is there to be turned away. A niche is labelled with catalog keys only."""
    rows = [row for row in _rows() if row.get("label")]
    for row in rows:
        if "niche" in row:
            keys = [row["niche"]] if isinstance(row["niche"], str) else row["niche"]
            assert keys and set(keys) <= set(niches.NICHES), row
            assert row["label"] in ("order", "vacancy"), row
    for niche in niches.NICHES:
        for label in ("order", "vacancy"):
            texts = [row["text"] for row in rows if row["label"] == label
                     and niche in ([row.get("niche")] if isinstance(row.get("niche"), str)
                                   else row.get("niche") or [])]
            assert texts, (niche, label)
            if niche != "dev":
                assert any(map(_cyrillic, texts)) and not all(map(_cyrillic, texts)), \
                    (niche, label, "in Russian and in English")
    rejects = [row["text"].lower() for row in rows if row["label"] in llm.REJECT_REASONS]
    for what in ("smm", "копирайтер", "copywriter", "дизайнер", "video editor",
                 "курс", "бесплатное тестовое", "equity"):
        assert any(what in text for text in rejects), what
    labels = {row["label"] for row in rows}
    assert {"not_niche", "ad", "self_promo", "no_pay", "closed"} <= labels, labels


def test_the_eval_refuses_a_niche_it_cannot_measure():
    """A niche that is no catalog key, or one on a post that should get no
    card, stops the run before any model is asked."""
    with _eval_module() as ev:
        good = {"text": "x", "label": "order", "niche": ["design", "dev"]}
        assert ev._labelled([good]) == [0]
        assert ev._labelled([dict(good, not_in=["three_d"])]) == [0]
        for bad in ({"text": "x", "label": "order", "niche": "smm"},
                    {"text": "x", "label": "order", "niche": []},
                    {"text": "x", "label": "not_niche", "niche": "design"},
                    dict(good, not_in=["dev"]), dict(good, not_in=["smm"]),
                    dict(good, not_in="three_d"), dict(good, not_in=[]),
                    {"text": "x", "label": "order", "not_in": ["dev"]}):
            try:
                ev._labelled([good, bad])
            except SystemExit:
                continue
            raise AssertionError(f"{bad} was measured")


def test_the_eval_expects_what_the_bot_does():
    """An order and a vacancy are wanted, as cards of their own kind; a reason
    and a doubtful card are no delivery."""
    with _eval_module() as ev:
        assert ev._wanted("order") and ev._wanted("vacancy")
        assert not any(ev._wanted(reason)
                       for reason in (*llm.REJECT_REASONS, "not_order", "doubtful"))

        def delivered(tier, label, outcome="order"):
            result = {"stage1": {"passed": True},
                      "stage2": {"outcome": outcome, "tier": tier}}
            return ev._delivered(result, label)

        assert delivered("a", "order") and delivered("v", "vacancy")
        assert not delivered("v", "order"), "an order read as a vacancy reaches the wrong readers"
        assert not delivered("a", "vacancy"), "and the other way round"
        assert not delivered("b", "order"), "a doubtful card is sent to nobody"
        assert not delivered(None, "no_pay", outcome="rejected")
        assert delivered("a", "no_pay"), "a reason let through is a card that should not be"
        assert not delivered("b", "doubtful") and delivered("a", "doubtful"), \
            "a post with only its role to quote is held back, and one let through is a fault"


def test_the_eval_counts_a_card_in_its_niche():
    """A card counts as rightly filed when stage 2 put it in every niche its
    row names; another niche besides is no fault, unless the row names it in
    `not_in` — a render filed under development too reaches developers — and
    such a card is listed apart. A row with none is not counted."""
    with _eval_module() as ev:
        def summary(label_niche, read, **more):
            row = {"text": "x", "label": "order", "niche": label_niche, **more}
            result = {"stage1": None, "stage2": {
                "outcome": "order", "tier": "a", "reject": None, "niches": read}}
            with contextlib.redirect_stdout(io.StringIO()):
                return ev._summary("t", [row], [None], [[result]], {2})

        def filed(label_niche, read, **more):
            return summary(label_niche, read, **more)["stats"]

        assert filed("design", ["design"])["niche_right"] == 1
        assert filed(["design", "dev"], ["design", "dev", "video"])["niche_right"] == 1
        assert filed(["design", "dev"], ["design"])["niche_right"] == 0
        assert filed("video", [])["niche_asked"] == 1
        render = {"not_in": ["dev"]}
        assert filed("three_d", ["three_d"], **render)["niche_right"] == 1
        assert filed("three_d", ["three_d", "video"], **render)["niche_right"] == 1
        wrong = summary("three_d", ["dev", "three_d"], **render)
        assert wrong["stats"]["niche_right"] == 0 and wrong["misfiled"] == [0]
        assert summary("three_d", ["three_d"], **render)["misfiled"] == []


def test_the_eval_reads_who_may_take_the_work_exactly():
    """A row's `only_from` is regions on a wanted post, or the run stops; a
    card reads it right only when stage 2's regions are exactly the row's,
    and one that keeps it from users it was for — a region where [] was
    labelled, or fewer than labelled — is counted and listed apart from one
    read wider, which only sends a card too many."""
    with _eval_module() as ev:
        good = {"text": "x", "label": "order", "only_from": ["us", "ca"]}
        assert ev._labelled([good, {"text": "y", "label": "vacancy", "only_from": []}]) == [0, 1]
        for bad in ({"text": "x", "label": "order", "only_from": ["US"]},
                    {"text": "x", "label": "order", "only_from": "us"},
                    {"text": "x", "label": "not_order", "only_from": []}):
            try:
                ev._labelled([good, bad])
            except SystemExit:
                continue
            raise AssertionError(f"{bad} was measured")

        def read(labelled, got):
            row = {"text": "Hiring, US only", "label": "order", "only_from": labelled}
            result = {"stage1": None, "stage2": {
                "outcome": "order", "tier": "a", "reject": None, "niches": [],
                "only_from": got}}
            with contextlib.redirect_stdout(io.StringIO()) as out:
                summary = ev._summary("t", [row], [None], [[result]], {2})
            stats = summary["stats"]
            return (stats["only_right"], stats.get("only_hides", 0), summary["hidden"],
                    summary["regions"], out.getvalue())

        assert read(["us"], ["us"])[:4] == (1, 0, [], [])
        assert read(["us", "ca"], ["ca", "us"])[:4] == (1, 0, [], []), "in any order"
        right, hides, hidden, wider, said = read([], ["us"])
        assert (right, hides, hidden, wider) == (0, 1, [0], [])
        assert "keeping a card from users it was for" in said and "1/1" in said, said
        assert "(only_from [])" in said and "only:us" in said, said
        assert read(["us", "ca"], ["us"])[:4] == (0, 1, [0], []), "Canadians left out"
        right, hides, hidden, wider, said = read(["eu"], [])
        assert (right, hides, hidden, wider) == (0, 0, [], [0]), "a condition missed loses nothing"
        assert "only_from misread, wider" in said
        assert read(["eu"], ["eu", "cis"])[:4] == (0, 0, [], [0])
