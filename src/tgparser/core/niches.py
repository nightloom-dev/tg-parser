"""The catalog of niches and sub-niches: what every post is read into, and what
a user will pick from.

One place for it, platform-neutral. Stage 2's prompt lists these keys
(`prompt_lines`), the code keeps only these keys out of its answer (`clean`),
and the bot's settings screens and the matching walk the same `CATALOG`. A key
is stored with every order and, later, in every user's settings, so a key
never changes once it is out; a label — in Russian, and in English (`en`) for
the readers the bot speaks English to — is only what the bot shows and can be
reworded at any time. Keys are unique across the whole catalog, sub-niches
included, so a sub-niche named without its niche still says which one it is.

A niche is added by appending a `Niche` to `CATALOG` (and the chats that carry
it, which the owner adds with /add). Nothing else has to know: the prompt, the
validation and the bot read it from here. Copywriting, SMM, targeting, SEO and
marketing are not niches; stage 2 rejects them as `not_niche`.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Sub:
    key: str
    # What the bot shows, in Russian — and in English (`en`) to whoever it
    # speaks English to.
    label: str
    # What the models are told falls under it, in English like the prompt.
    hint: str
    en: str = field(kw_only=True)

    def named(self, lang: str) -> str:
        return self.en if lang == "en" else self.label


@dataclass(frozen=True)
class Niche:
    key: str
    label: str
    hint: str
    # Heads the niche on a card and on a settings button.
    icon: str
    subs: tuple[Sub, ...]
    en: str = field(kw_only=True)

    def named(self, lang: str) -> str:
        return self.en if lang == "en" else self.label


CATALOG: tuple[Niche, ...] = (
    Niche("dev", "Разработка", "software development of any kind", "💻", (
        Sub("frontend", "Фронтенд", "web interfaces, layout from a design (вёрстка), React, Vue",
            en="Frontend"),
        Sub("backend", "Бэкенд", "servers, APIs, databases", en="Backend"),
        Sub("fullstack", "Фулстек", "a web application front to back", en="Full-stack"),
        Sub("mobile", "Мобильные приложения", "iOS, Android, Flutter, React Native",
            en="Mobile apps"),
        Sub("bots", "Боты", "Telegram, WhatsApp and other chat bots", en="Bots"),
        Sub("automation", "Автоматизация и интеграции",
            "n8n, Make, Zapier, API and webhook glue, CRM integrations, scripts that automate work",
            en="Automation and integrations"),
        Sub("cms", "Сайты на CMS и no-code",
            "WordPress, Tilda, Webflow, Shopify, Bitrix and other site builders",
            en="CMS and no-code sites"),
        Sub("web3", "Web3", "smart contracts, dApps, crypto", en="Web3"),
        Sub("devops", "DevOps и серверы", "servers, deployment, CI/CD, cloud, administration",
            en="DevOps and servers"),
        Sub("ai", "AI и LLM", "LLM and ChatGPT integrations, AI agents, machine learning",
            en="AI and LLM"),
        Sub("parsing", "Парсинг и данные", "scrapers, data collection and processing",
            en="Scraping and data"),
    ), en="Development"),
    Niche("design", "Дизайн", "visual design", "🎨", (
        Sub("uiux", "UI/UX и веб-дизайн", "interfaces and web design: sites, apps, Figma mockups",
            en="UI/UX and web design"),
        Sub("brand", "Логотипы и фирменный стиль", "logos, brand identity, brand books",
            en="Logos and branding"),
        Sub("graphics", "Графика и визуал для соцсетей",
            "banners, social media visuals, covers, print", en="Graphics and social media"),
        Sub("presentations", "Презентации", "slide decks", en="Presentations"),
        Sub("marketplace", "Карточки для маркетплейсов",
            "product cards and infographics for Wildberries, Ozon and other marketplaces",
            en="Marketplace product cards"),
        Sub("illustration", "Иллюстрации", "drawings, characters, stickers", en="Illustration"),
    ), en="Design"),
    Niche("video", "Видео", "video production", "🎬", (
        Sub("editing", "Монтаж", "cutting and editing footage, YouTube videos", en="Editing"),
        Sub("shorts", "Короткие вертикальные видео", "Reels, Shorts, TikTok",
            en="Short vertical video"),
        Sub("motion", "Моушн-дизайн", "animated graphics, explainer animation",
            en="Motion design"),
        Sub("animation", "3D и анимация", "3D modelling and rendering, 2D and 3D animation",
            en="3D and animation"),
    ), en="Video"),
)

NICHES: dict[str, Niche] = {n.key: n for n in CATALOG}
# Which niche a sub-niche belongs to: a model that files "uiux" under "dev"
# still named a design sub-niche, and keeps it.
_OWNER: dict[str, str] = {s.key: n.key for n in CATALOG for s in n.subs}


def label(niche: str, sub: str | None = None, lang: str = "ru") -> str:
    """The label of a niche, or of one of its sub-niches, in Russian or in
    English (`lang`); the key itself for one the catalog no longer has, so
    an old order still draws."""
    found = NICHES.get(niche)
    if found is None:
        return sub or niche
    if sub is None:
        return found.named(lang)
    return next((s.named(lang) for s in found.subs if s.key == sub), sub)


def prompt_lines() -> str:
    """The catalog as stage 2's prompt lists it: a line per niche, its key and
    its sub-niches' keys, each with what falls under it."""
    return "\n".join(
        f'  "{n.key}" ({n.hint}): '
        + "; ".join(f'"{s.key}" — {s.hint}' for s in n.subs)
        for n in CATALOG
    )


def _key(word: object) -> str:
    return str(word).strip().lower()


def clean(raw: object) -> dict[str, list[str]]:
    """Stage 2's niches, catalog keys only, as {niche: [sub-niche, ...]}.

    Asked for as a dict of niche to sub-niches, and taken as a model writes it
    instead: a list of niches, of "niche/sub" or of bare sub-niches, or one
    word. Anything the catalog does not have is dropped; a niche with no
    sub-niche is kept with an empty list, which says the post is in that niche
    and its sub-niche could not be told. Niches and sub-niches come out in
    catalog order, so the same answer is always stored the same way.
    """
    pairs: list[tuple[str, str | None]] = []
    if isinstance(raw, dict):
        for niche, subs in raw.items():
            subs = subs if isinstance(subs, list | tuple) else [subs] if subs else []
            pairs.append((_key(niche), None))
            pairs += [(_key(niche), _key(s)) for s in subs if s]
    elif isinstance(raw, list | tuple | str):
        for word in [raw] if isinstance(raw, str) else raw:
            if not isinstance(word, str):
                continue
            niche, _, sub = _key(word).replace(".", "/").replace(":", "/").partition("/")
            pairs.append((niche, sub or None))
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
    return {
        n.key: [s.key for s in n.subs if s.key in found[n.key]]
        for n in CATALOG if n.key in found
    }


def tags(niches: object, lang: str = "ru") -> str:
    """A card's niche line: «🎨 Дизайн: Логотипы и фирменный стиль», a niche
    per part, in the reader's language. Empty for a post read before niches
    were (an older order)."""
    if not isinstance(niches, dict):
        return ""
    parts = []
    for niche, subs in niches.items():
        icon = NICHES[niche].icon + " " if niche in NICHES else ""
        named = ", ".join(label(niche, s, lang) for s in subs or ())
        parts.append(f"{icon}{label(niche, None, lang)}" + (f": {named}" if named else ""))
    return " · ".join(parts)
