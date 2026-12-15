"""The catalog of niches and sub-niches: what every post is read into, and what
a user will pick from.

One place for it, platform-neutral. Stage 2's prompt lists these keys
(`prompt_lines`), the code keeps only these keys out of its answer (`clean`),
and the bot's settings screens and the matching walk the same `CATALOG`. A key
is stored with every order and, later, in every user's settings, so a key
never changes once it is out; a label is only what the bot shows and can be
reworded at any time. Keys are unique across the whole catalog, sub-niches
included, so a sub-niche named without its niche still says which one it is.

A niche is added by appending a `Niche` to `CATALOG` (and the chats that carry
it, which the owner adds with /add). Nothing else has to know: the prompt, the
validation and the bot read it from here. Copywriting, SMM, targeting, SEO and
marketing are not niches; stage 2 rejects them as `not_niche` — except for a
crypto, blockchain or web3 project, where Web3 takes any role.

Web3's sub-niches are roles, not technologies: its listings come mostly from
the crypto job boards, where a developer is one role of many, and a user picks
the roles they are after. Web3 development is filed under both Development
(`web3`) and Web3 (`contracts`), so neither niche's readers lose it.

A niche is what is handed over, not the tool it is made with: a model, a
render or a scene made in Blender is 3D, never development, which is building
software, in code or on a builder. 3D animation is filed under both Video (`animation`) and 3D (`anim3d`):
the code adds the first wherever the second is named (`ALSO`), so the video
readers who picked animation before 3D was a niche keep it.
"""

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Sub:
    key: str
    # What the bot shows, in Russian.
    label: str
    # What the models are told falls under it, in English like the prompt.
    hint: str


@dataclass(frozen=True)
class Niche:
    key: str
    label: str
    hint: str
    # Heads the niche on a card and on a settings button.
    icon: str
    subs: tuple[Sub, ...]


CATALOG: tuple[Niche, ...] = (
    Niche("dev", "Разработка", "software development of any kind, in code or on a builder",
          "💻", (
        Sub("frontend", "Фронтенд", "web interfaces, layout from a design (вёрстка), React, Vue"),
        Sub("backend", "Бэкенд", "servers, APIs, databases"),
        Sub("fullstack", "Фулстек", "a web application front to back"),
        Sub("mobile", "Мобильные приложения", "iOS, Android, Flutter, React Native"),
        Sub("bots", "Боты", "Telegram, WhatsApp and other chat bots"),
        Sub("automation", "Автоматизация и интеграции",
            "n8n, Make, Zapier, API and webhook glue, CRM integrations, scripts that automate work"),
        Sub("cms", "Сайты на CMS и no-code",
            "WordPress, Tilda, Webflow, Shopify, Bitrix and other site builders"),
        Sub("web3", "Web3", "smart contracts, dApps, crypto"),
        Sub("devops", "DevOps и серверы", "servers, deployment, CI/CD, cloud, administration"),
        Sub("ai", "AI и LLM", "LLM and ChatGPT integrations, AI agents, machine learning"),
        Sub("parsing", "Парсинг и данные", "scrapers, data collection and processing"),
    )),
    Niche("design", "Дизайн", "visual design", "🎨", (
        Sub("uiux", "UI/UX и веб-дизайн", "interfaces and web design: sites, apps, Figma mockups"),
        Sub("brand", "Логотипы и фирменный стиль", "logos, brand identity, brand books"),
        Sub("graphics", "Графика и визуал для соцсетей",
            "banners, social media visuals, covers, print"),
        Sub("presentations", "Презентации", "slide decks"),
        Sub("marketplace", "Карточки для маркетплейсов",
            "product cards and infographics for Wildberries, Ozon and other marketplaces"),
        Sub("illustration", "Иллюстрации", "drawings, characters, stickers"),
    )),
    Niche("video", "Видео", "video production", "🎬", (
        Sub("editing", "Монтаж", "cutting and editing footage, YouTube videos"),
        Sub("shorts", "Короткие вертикальные видео", "Reels, Shorts, TikTok"),
        Sub("motion", "Моушн-дизайн", "animated graphics, explainer animation"),
        Sub("animation", "Анимация",
            "2D and 3D animation: animated characters, scenes, cartoons"),
    )),
    Niche("three_d", "3D-графика",
          "3D graphics: models, renders and 3D animation, in Blender, 3ds Max, Cinema 4D, "
          "Maya, ZBrush, Houdini and the like", "🧊", (
        Sub("models3d", "Моделирование и ассеты",
            "3D models and assets: characters, props, game models and environments, "
            "sculpting, retopology, texturing"),
        Sub("viz3d", "Визуализация и рендеры",
            "renders and visualization: product shots, interiors, exteriors, architecture"),
        Sub("anim3d", "3D-анимация", "3D animation of products, characters and scenes"),
        Sub("print3d", "3D-печать и CAD",
            "models for 3D printing, CAD and engineering models: SolidWorks, Fusion 360, КОМПАС"),
    )),
    Niche("crypto", "Web3", "any role at a crypto, blockchain or web3 project or company", "🪙", (
        Sub("contracts", "Смарт-контракты и блокчейн",
            "smart contracts, Solidity, Rust, dApps, protocols, blockchain and node engineering"),
        Sub("growth", "Маркетинг и рост",
            "marketing, growth, content, KOLs and social media for a crypto project"),
        Sub("community", "Комьюнити и модерация",
            "community management, moderation, ambassadors, Discord and Telegram communities"),
        Sub("bizdev", "BD и продажи", "business development, partnerships, sales, exchange listings"),
        Sub("research", "Аналитика и ресёрч",
            "research, tokenomics, on-chain and market analytics, trading"),
        Sub("operations", "Продукт, операции и другое",
            "product, operations, support, HR, legal and any other role at a web3 company"),
    )),
)

NICHES: dict[str, Niche] = {n.key: n for n in CATALOG}
# Which niche a sub-niche belongs to: a model that files "uiux" under "dev"
# still named a design sub-niche, and keeps it.
_OWNER: dict[str, str] = {s.key: n.key for n in CATALOG for s in n.subs}
# A sub-niche whose posts are another's too, whoever reads the second: 3D
# animation is animation, and the video readers who picked it before 3D was
# a niche of its own keep getting it. One way only: animation may be 2D.
ALSO: dict[str, str] = {"anim3d": "animation"}
# The twin named under the first's niche is the first: {"three_d":
# ["animation"]} is 3D animation, and read as Video's alone it would leave
# every reader of 3D without it.
_BACK: dict[tuple[str, str], str] = {(_OWNER[sub], twin): sub for sub, twin in ALSO.items()}
# A key as a model may spell it from the label shown beside it: a key starts
# with a letter, and "3D graphics" reads as "3d".
_SPELLED: dict[str, str] = {"3d": "three_d"}


def label(niche: str, sub: str | None = None) -> str:
    """The Russian label of a niche, or of one of its sub-niches; the key
    itself for one the catalog no longer has, so an old order still draws."""
    found = NICHES.get(niche)
    if found is None:
        return sub or niche
    if sub is None:
        return found.label
    return next((s.label for s in found.subs if s.key == sub), sub)


def prompt_lines() -> str:
    """The catalog as stage 2's prompt lists it: a line per niche, its key and
    its sub-niches' keys, each with what falls under it."""
    return "\n".join(
        f'  "{n.key}" ({n.hint}): '
        + "; ".join(f'"{s.key}" — {s.hint}' for s in n.subs)
        for n in CATALOG
    )


def _key(word: object) -> str:
    key = str(word).strip().lower()
    return _SPELLED.get(key, key)


def clean(raw: object) -> dict[str, list[str]]:
    """Stage 2's niches, catalog keys only, as {niche: [sub-niche, ...]}.

    Asked for as a dict of niche to sub-niches, and taken as a model writes it
    instead: a list of niches, of "niche/sub" or of bare sub-niches, or one
    word. Anything the catalog does not have is dropped; a niche with no
    sub-niche is kept with an empty list, which says the post is in that niche
    and its sub-niche could not be told. Niches and sub-niches come out in
    catalog order, so the same answer is always stored the same way.

    A niche named only for sub-niches the catalog files under another —
    {"dev": ["uiux"]} — is not kept: they move to their own niche, and the one
    left behind with [] would read as "any sub-niche" and send a web-design
    order to every developer. One of its own, or one the catalog does not
    know, keeps it.

    A sub-niche of `ALSO` brings its twin with it: 3D animation is Video's
    animation too — unless the twin's niche is named with no sub-niche, which
    takes every one already — and the twin named under the first's niche is
    the first. A niche spelled from its label ("3d") is read as its key.
    """
    pairs: list[tuple[str, str | None]] = []
    if isinstance(raw, dict):
        for niche, subs in raw.items():
            subs = subs if isinstance(subs, list | tuple) else [subs] if subs else []
            niche = _key(niche)
            named = [_BACK.get((niche, _key(s)), _key(s)) for s in subs if s]
            home = _OWNER.get(niche, niche)
            if not named or any(_OWNER.get(s, home) == home for s in named):
                pairs.append((niche, None))
            pairs += [(niche, s) for s in named]
    elif isinstance(raw, list | tuple | str):
        for word in [raw] if isinstance(raw, str) else raw:
            if not isinstance(word, str):
                continue
            niche, _, sub = _key(word).replace(".", "/").replace(":", "/").partition("/")
            niche = _SPELLED.get(niche, niche)
            pairs.append((niche, _BACK.get((niche, sub), sub) or None))
    found: dict[str, set[str]] = {}
    for niche, sub in pairs:
        if sub is None and niche in _OWNER:
            # A bare sub-niche where a niche was asked for.
            niche, sub = _OWNER[niche], niche
        if sub is not None and sub in _OWNER:
            niche = _OWNER[sub]
        elif sub is not None:
            sub = None
        if niche not in NICHES:
            continue
        found.setdefault(niche, set())
        if sub:
            found[niche].add(sub)
    for sub, twin in ALSO.items():
        # A twin's niche the model named with no sub-niche is any of them
        # already: narrowed to the twin, it would miss its other readers.
        if sub in found.get(_OWNER[sub], ()) and found.get(_OWNER[twin]) != set():
            found.setdefault(_OWNER[twin], set()).add(twin)
    return {
        n.key: [s.key for s in n.subs if s.key in found[n.key]]
        for n in CATALOG if n.key in found
    }


def tags(niches: object, name: Callable[..., str] = label) -> str:
    """A card's niche line: «🎨 Дизайн: Логотипы и фирменный стиль», a niche
    per part. Empty for a post read before niches were (an older order).
    `name` words a niche or a sub-niche: `label`, or another language's."""
    if not isinstance(niches, dict):
        return ""
    parts = []
    for niche, subs in niches.items():
        icon = NICHES[niche].icon + " " if niche in NICHES else ""
        named = ", ".join(name(niche, s) for s in subs or ())
        parts.append(f"{icon}{name(niche)}" + (f": {named}" if named else ""))
    return " · ".join(parts)
