"""The catalog of niches and sub-niches, and what stage 2's answer keeps of it.

Run through test_pipeline.py at the repo root.
"""

import re

from src.tgparser.core import niches


def test_the_catalog_is_the_visions_table():
    """The niches and their sub-niches, as docs/product/vision.md lists them.
    A key is stored with every order and every user's settings: ASCII, and
    unique across the whole catalog, so a sub-niche alone says its niche."""
    assert [n.key for n in niches.CATALOG] == ["dev", "design", "video", "three_d", "crypto"]
    assert [len(n.subs) for n in niches.CATALOG] == [21, 11, 10, 8, 13]
    keys = [n.key for n in niches.CATALOG] + [s.key for n in niches.CATALOG for s in n.subs]
    assert len(keys) == len(set(keys)), "a key twice"
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", k) for k in keys), keys
    for n in niches.CATALOG:
        assert n.label and n.icon and n.hint
        for s in n.subs:
            assert s.label and s.hint and s.label != s.key, s
    assert niches.label("design") == "Дизайн"
    assert niches.label("video", "editing") == "Монтаж"
    assert niches.label("gone", "old") == "old", "an old order still draws"
    lines = niches.prompt_lines()
    assert all(f'"{k}"' in lines for k in keys), "the prompt lists every key"


def test_a_niche_the_model_invents_is_dropped():
    """Only catalog keys survive, however the model wrote them; a niche with
    no sub-niche is kept, empty."""
    assert niches.clean({"design": ["brand", "copywriting"], "smm": ["reels"]}) == {
        "design": ["brand"]}, "an invented sub-niche and an invented niche go"
    assert niches.clean({"video": []}) == {"video": []}, "a niche with no sub-niche is valid"
    assert niches.clean({"Dev": "Frontend"}) == {"dev": ["frontend"]}, "case and a bare string"
    assert niches.clean({"dev": ["uiux", "frontend"]}) == {
        "dev": ["frontend"], "design": ["uiux"]}, "a sub-niche filed under the wrong niche moves"
    assert niches.clean(["design/brand", "video", "shorts"]) == {
        "design": ["brand"], "video": ["shorts"]}, "a list, as a model may write one"
    assert niches.clean({"design": ["illustration", "brand", "brand"]}) == {
        "design": ["brand", "illustration"]}, "catalog order, once each"
    for nothing in (None, "", [], {}, 42, {"marketing": []}, ["seo"], [{"dev": 1}]):
        assert niches.clean(nothing) == {}, nothing


def test_a_niche_named_only_for_another_s_sub_niche_is_not_kept():
    """A sub-niche filed under the wrong niche moves to its own, and the niche
    it was filed under goes with it unless something of its own is left: kept
    with [] it read as "this niche, any sub-niche", and a web-design order
    filed as {"dev": ["uiux"]} reached every developer. The list form of the
    same answer always said so."""
    assert niches.clean({"dev": ["uiux"]}) == {"design": ["uiux"]}
    assert niches.clean({"video": ["brand"]}) == {"design": ["brand"]}
    assert niches.clean({"dev": "uiux"}) == {"design": ["uiux"]}, "a bare string"
    assert niches.clean({"dev": ["uiux"]}) == niches.clean(["dev/uiux"]), "both spellings agree"
    assert niches.clean({"dev": ["uiux", "frontend"]}) == {
        "dev": ["frontend"], "design": ["uiux"]}, "a sub-niche of its own keeps it"
    assert niches.clean({"dev": ["uiux", "landing"]}) == {"dev": [], "design": ["uiux"]}, \
        "so does one the catalog does not know: the model saw development in it"
    assert niches.clean({"dev": [], "design": ["uiux"]}) == {"dev": [], "design": ["uiux"]}, \
        "a niche named with nothing under it is kept as it always was"
    assert niches.clean({"uiux": ["brand"]}) == {"design": ["uiux", "brand"]}, \
        "a sub-niche named as a niche, with a sub-niche of its own niche"


def test_3d_is_a_niche_and_its_animation_is_video_s_too():
    """A render made in Blender reached developers: 3D is a niche of its own.
    Its animation is filed under Video's animation as well, by the code and
    not only by the prompt, so the video readers who picked animation before
    keep it; animation alone may be 2D, and brings no 3D with it."""
    both = {"video": ["animation"], "three_d": ["anim3d"]}
    assert niches.clean({"three_d": ["anim3d"]}) == both
    assert niches.clean(["anim3d"]) == both, "a bare sub-niche, as a list"
    assert niches.clean({"video": ["anim3d"]}) == both, "filed under video, still both"
    assert niches.clean({"video": ["animation"]}) == {"video": ["animation"]}, "one way only"
    assert niches.clean({"three_d": ["animation"]}) == both, \
        "Video's animation filed under 3D is 3D animation, and 3D keeps it"
    assert niches.clean(["3d/animation"]) == both and niches.clean({"3d": "animation"}) == both
    assert niches.clean({"video": [], "three_d": ["anim3d"]}) == {
        "video": [], "three_d": ["anim3d"]}, "any sub-niche of Video is not narrowed to one"
    # A word a model may write under another niche is no 3D sub-niche: the
    # keys say 3D, so a flyer to print stays design and an ML model dev.
    assert niches.clean({"design": ["print"]}) == {"design": []}
    assert niches.clean({"dev": ["ai", "models"]}) == {"dev": ["ai"]}
    assert niches.clean({"dev": ["parsing", "viz"]}) == {"dev": ["parsing"]}
    assert niches.clean({"three_d": ["viz3d"], "dev": []}) == {"dev": [], "three_d": ["viz3d"]}
    assert all(sub in niches._OWNER and twin in niches._OWNER
               for sub, twin in niches.ALSO.items()), "both ends are catalog keys"
    # "3D graphics" reads as "3d" to a model, and a key starts with a letter.
    assert niches.clean({"3D": []}) == {"three_d": []}
    assert niches.clean(["3d/viz3d", "3d"]) == {"three_d": ["viz3d"]}
    assert niches.label("three_d", "viz3d") == "Визуализация и рендеры"


def test_the_sub_niches_cut_out_of_older_ones_stay_in_their_niche():
    """SPLIT gives a profile narrowed to an old sub-niche the ones cut out of
    it: each a key of the catalog, of the same niche and not the old one."""
    for old, new in niches.SPLIT.items():
        assert new and old not in new
        assert all(niches._OWNER[key] == niches._OWNER[old] for key in new), old


def test_a_card_names_its_niche():
    assert niches.tags({"design": ["brand"]}) == "🎨 Дизайн: Логотипы и фирменный стиль"
    assert niches.tags({"dev": [], "video": ["editing", "motion"]}) == \
        "💻 Разработка · 🎬 Видео: Монтаж, Моушн-дизайн"
    assert niches.tags(None) == "" and niches.tags({}) == "", "an order read before niches"
