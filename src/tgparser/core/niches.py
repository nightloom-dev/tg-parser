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

A sub-niche of Web3 that names a role other niches have too starts with
`web3_`: a key says whose it is wherever it stands (`clean` moves it to its
own niche), and a bare "support" or "product" under Development would send a
staff job at any software company to Web3's readers.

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
        Sub("desktop", "Десктоп", "desktop programs, browser extensions, plugins and add-ons"),
        Sub("gamedev", "Геймдев",
            "a game's code and logic: Unity, Unreal, Godot, Roblox, Minecraft, game servers, mods"),
        Sub("bots", "Боты", "Telegram, WhatsApp and other chat bots"),
        Sub("automation", "Автоматизация и интеграции",
            "n8n, Make, Zapier, API and webhook glue, CRM integrations, scripts that automate work"),
        Sub("cms", "Сайты на CMS и no-code",
            "WordPress, Tilda, Webflow, Bitrix, Bubble and other site and app builders"),
        Sub("shops", "Интернет-магазины",
            "online stores on any platform: Shopify, WooCommerce, OpenCart, Magento, their "
            "themes, apps and checkout"),
        Sub("erp", "1С, CRM и ERP",
            "1C, Salesforce, SAP, Microsoft Dynamics, Odoo, Workday, ServiceNow: development "
            "and setup"),
        Sub("web3", "Web3", "smart contracts, dApps, crypto"),
        Sub("devops", "DevOps и серверы", "servers, deployment, CI/CD, cloud, administration"),
        Sub("security", "Безопасность", "security engineering, pentests, code and smart contract "
            "audits, malware cleanup"),
        Sub("qa", "Тестирование", "QA, manual testing, test automation"),
        Sub("embedded", "Embedded и IoT",
            "firmware, microcontrollers, Arduino, Raspberry Pi, robotics, drones, electronics"),
        Sub("ai", "AI и LLM", "LLM and ChatGPT integrations, AI agents, RAG, prompts, voice AI"),
        Sub("ml", "ML и Data Science",
            "models trained or tuned: machine learning, data science, computer vision, "
            "recommendations, MLOps"),
        Sub("parsing", "Парсинг", "scrapers, collecting data from sites"),
        Sub("data", "Данные и BI",
            "data engineering and analytics: ETL, warehouses, SQL reports, dashboards, "
            "Power BI, Excel"),
        Sub("lead", "Тимлиды и архитекторы",
            "tech and team leads, engineering managers, CTOs, software architects, system "
            "analysts"),
    )),
    Niche("design", "Дизайн", "visual design", "🎨", (
        Sub("uiux", "UI/UX и интерфейсы",
            "interfaces of apps, dashboards and services, UX research, design systems, Figma"),
        Sub("webdesign", "Дизайн сайтов", "the look of a site: landing pages, stores, redesigns"),
        Sub("brand", "Логотипы и фирменный стиль", "logos, brand identity, brand books"),
        Sub("graphics", "Графика и визуал для соцсетей",
            "social media visuals, banners and graphic design of no narrower kind"),
        Sub("adcreative", "Рекламные креативы", "static ads: creatives, ad banners"),
        Sub("covers", "Обложки и превью",
            "YouTube thumbnails, covers of books, music, podcasts and videos"),
        Sub("packaging", "Печать и упаковка",
            "print and packaging: flyers, brochures, menus, labels, clothing and merch"),
        Sub("presentations", "Презентации", "slide decks"),
        Sub("marketplace", "Карточки для маркетплейсов",
            "product cards and infographics for Wildberries, Ozon and other marketplaces"),
        Sub("illustration", "Иллюстрации",
            "drawings, characters, comics, book illustrations, stickers, tattoos"),
        Sub("gameart", "Арт для игр",
            "2D game art: sprites, pixel art, characters, backgrounds, icons, game interfaces"),
    )),
    Niche("video", "Видео", "video production", "🎬", (
        Sub("editing", "Монтаж", "cutting and editing footage, whatever its format"),
        Sub("shorts", "Короткие вертикальные видео", "Reels, Shorts, TikTok"),
        Sub("youtube", "YouTube и длинные видео",
            "long videos: YouTube, vlogs, documentaries, lectures and courses"),
        Sub("podcasts", "Подкасты", "podcasts, interviews, webinars, streams"),
        Sub("videoads", "Реклама и UGC", "video ads, promos, UGC, product and brand videos"),
        Sub("aivideo", "AI-видео",
            "video generated with AI: Sora, Veo, Runway, Kling, HeyGen, AI avatars"),
        Sub("motion", "Моушн-дизайн", "animated graphics, explainer animation"),
        Sub("animation", "Анимация",
            "2D and 3D animation: animated characters, scenes, cartoons"),
        Sub("vfx", "VFX и цвет", "visual effects, compositing, colour grading"),
        Sub("filming", "Съёмка", "filming: videographers, camera operators, directors"),
    )),
    Niche("three_d", "3D-графика",
          "3D graphics: models, renders and 3D animation, in Blender, 3ds Max, Cinema 4D, "
          "Maya, ZBrush, Houdini and the like", "🧊", (
        Sub("models3d", "Моделирование", "3D models of any kind, texturing, retopology"),
        Sub("assets3d", "Ассеты для игр",
            "game models: props, weapons, environments, levels, low poly, Unity and Unreal assets"),
        Sub("chars3d", "Персонажи", "3D characters and creatures: sculpting, avatars, rigging"),
        Sub("viz3d", "Визуализация и рендеры",
            "renders and visualization of any kind, product shots included"),
        Sub("interior3d", "Интерьеры и архитектура",
            "renders and models of interiors, exteriors, buildings and landscapes"),
        Sub("anim3d", "3D-анимация", "3D animation of products, characters and scenes"),
        Sub("print3d", "3D-печать", "models for 3D printing, STL files"),
        Sub("cad", "CAD и чертежи",
            "engineering models and drawings: SolidWorks, AutoCAD, Fusion 360, Revit, КОМПАС"),
    )),
    Niche("crypto", "Web3", "any role at a crypto, blockchain or web3 project or company", "🪙", (
        Sub("contracts", "Смарт-контракты и блокчейн",
            "smart contracts, Solidity, Rust, dApps, protocols, blockchain and node engineering"),
        Sub("web3_dev", "Разработка",
            "other engineering at a web3 company: frontend, backend, mobile, DevOps, security, "
            "QA, data, AI"),
        Sub("growth", "Маркетинг и рост",
            "marketing, growth, content, KOLs and social media for a crypto project"),
        Sub("community", "Комьюнити и модерация",
            "community management, moderation, ambassadors, Discord and Telegram communities"),
        Sub("bizdev", "BD и продажи",
            "business development, partnerships, sales, account management, exchange listings"),
        Sub("research", "Аналитика и ресёрч",
            "research, tokenomics, on-chain and market analytics"),
        Sub("web3_trading", "Трейдинг", "traders, market making, quantitative strategies"),
        Sub("web3_product", "Продукт и проекты",
            "product, project and program management at a web3 company"),
        Sub("web3_support", "Поддержка", "customer support at a web3 company"),
        Sub("web3_legal", "Юристы и комплаенс",
            "legal, compliance, AML and KYC, risk, licensing at a web3 company"),
        Sub("web3_finance", "Финансы",
            "finance, accounting, treasury, tax, payroll at a web3 company"),
        Sub("web3_hr", "HR и рекрутинг", "HR, people, recruiting at a web3 company"),
        Sub("operations", "Операции и другое",
            "operations, administration and any other role at a web3 company"),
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
# The sub-niches cut out of older ones on 2026-12-24: old key -> the new ones.
# A profile narrowed to an old one asked for the whole of what it was then, so
# it takes the new ones too, once (store._split_subs); from there each is
# turned on and off on its own.
SPLIT: dict[str, tuple[str, ...]] = {
    "cms": ("shops",),
    "ai": ("ml",),
    "parsing": ("data",),
    "uiux": ("webdesign",),
    "graphics": ("adcreative", "covers", "packaging"),
    "illustration": ("gameart",),
    "editing": ("youtube", "podcasts", "videoads", "vfx"),
    "shorts": ("videoads",),
    "models3d": ("assets3d", "chars3d"),
    "viz3d": ("interior3d",),
    "print3d": ("cad",),
    "research": ("web3_trading",),
    "operations": ("web3_dev", "web3_product", "web3_support", "web3_legal", "web3_finance",
                   "web3_hr"),
}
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
