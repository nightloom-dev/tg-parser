"""LLM pipeline over OpenAI-compatible endpoints.

Stage 1 classifies a *batch* of bare messages (cheap model, no context) — one
request per ~20 messages instead of one per message. Stage 2 re-reads only the
survivors with their preceding messages, applies the strict criteria, and
extracts fields. Whatever fails those criteria is tiered down, never dropped.

Nothing else is asked of a model about an order once stage 2 has read it:
what it parsed is what the card says.

Every call runs on a chain of models (MODEL_* and config.links): free ones
first, a stable paid one last. One that is rate-limited or down is skipped
until it answers again, and the call goes to the next in line at once. Only
when none of them can take it does the call wait, the way it always did for
the one provider there used to be.
"""

import asyncio
import contextlib
import contextvars
import copy
import email.utils
import hashlib
import html
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from datetime import datetime

import openai
from openai import AsyncOpenAI

from . import config, facts, niches, notify, store
from .config import cfg

log = logging.getLogger(__name__)

_clients: dict[str, AsyncOpenAI] = {}

# The last answer a _json_call got in this task: {"model": who served it,
# "data": the object, as the caller goes on to shape it, "raw": a copy of it as
# the model wrote it, "prompt": the version of the system prompt it answered}.
# The journal reads it after classify and
# parse, which return only what the pipeline acts on. Per
# task, so two posts at stage 2 at once never read each other's; set to None
# by whoever reads it before the call, so a call that got no answer leaves
# nothing behind to be mistaken for one.
last_answer: contextvars.ContextVar[dict | None] = contextvars.ContextVar("llm_last", default=None)


def client(provider: str = config.DEFAULT_PROVIDER) -> AsyncOpenAI:
    """The SDK client for one provider, made on its first call."""
    if (made := _clients.get(provider)) is None:
        p = cfg.providers[provider]
        # No retries of the SDK's own: _request is the one retry policy, and
        # the SDK's would triple every probe and every timeout under it.
        made = _clients[provider] = AsyncOpenAI(
            base_url=p.base_url, api_key=p.api_key, timeout=p.timeout, max_retries=0,
        )
    return made


CLASSIFY_PROMPT = """\
You screen messages from freelance chats and job boards for a feed of paid work \
in five niches: software development, design, video, 3D graphics and Web3. Decide \
which ones are someone LOOKING TO HIRE in one of them, for an order (a project, a \
task, a contract) or for a job on their own staff (a vacancy).

The niches:
- Development: backend, frontend, fullstack, mobile, Telegram and other bots, \
workflow automation and integrations (n8n, Make, Zapier, API and webhook glue), \
sites on WordPress, Tilda, Webflow or Shopify, Web3, devops, AI and LLM \
integrations, machine learning, parsing and data, 1C, CRM and ERP systems, QA, \
security, game dev, desktop programs, embedded. Building an automation \
counts even when what it automates does not: an n8n workflow for a sales team is \
development, doing the sales is not. Development is building software, in \
code or on a builder; a 3D model or a render is 3D graphics, whatever tool it is \
made in.
- Design: UI/UX and web design, logos and brand identity, graphics and social \
media visuals, ad creatives, covers and thumbnails, print and packaging, \
presentations, marketplace product cards and infographics, illustration, 2D game \
art.
- Video: editing, short vertical video (Reels, Shorts, TikTok), video ads and \
UGC, AI-generated video, motion design, 2D and 3D animation, VFX, filming.
- 3D graphics: 3D models and assets, renders and visualization (products, \
interiors, architecture), 3D animation, models for 3D printing and CAD — in \
Blender, 3ds Max, Cinema 4D, Maya, ZBrush and the like.
- Web3: any role at a crypto, blockchain or web3 project or company: smart \
contracts and blockchain engineering, marketing and growth, community and \
moderation, business development and sales, research and analytics, product, \
operations and support.
Everything else is no, however well paid, unless it is for a crypto, blockchain \
or web3 project: SMM, targeting and ads, SEO, copywriting, marketing, \
marketplace and Avito managers, support, moderation, sales, mass-mailing, \
account farming, cold calls, manual data entry.

Say yes for: freelance orders and project work, "ищу разработчика", "нужен \
дизайнер", "нужен монтажёр", project briefs, RFPs, vacancies on staff in these \
niches — full-time or part-time, office or remote — and fragments that look like \
the start or continuation of one. Also yes for a business owner or founder \
asking whom to hire, or which agency or freelancer to pick, to build or fix \
their own site, app or bot, or to make their design or video — a question like \
that is a client with a task, not chatter. A request that bundles SEO or \
marketing with building or rebuilding the site is yes for the build. A job \
listing of only a title, a company and a place is judged by the title alone.
Say no, even when unsure, for: freelancers, designers, video editors or studios \
advertising themselves, portfolio and price-list posts, job-seeker CVs, course \
and channel ads, digests of several openings, chatter, memes, and any role \
outside the five niches. Also no for posts that promise money with no stated \
task ("лёгкий заработок", "подробности в личке").

Within the five niches, recall matters more than precision: when a message \
might be an order or a vacancy in one of them, say yes. That leniency never \
extends to the categories above.

Return JSON only: {"ids": [<id of every message that qualifies>]}"""

PARSE_PROMPT = """\
Read the CANDIDATE message for a feed of paid work in five niches — software \
development, design, video, 3D graphics and Web3 — read by freelancers and by people \
looking for a staff job. The PRECEDING messages are context from the same chat and may hold \
parts of the same post. POSTED IN, when present, names the board or thread the \
message was posted in: it is the setting, not part of the message, and never a \
source for "evidence".

Stage 1 was deliberately loose, so most of what reaches you does not qualify. \
You are the strict gate: apply the criteria below literally, never stretch them \
to fit.

QUALIFIES: somebody paying for concrete work in one of the niches, in either \
"section": an "order" is work with an end — a result to hand over, or a stated \
term; a "vacancy" is a person wanted for a role. Never decide it by the words \
"hiring", "freelance", "contract", "contractor", "remote" or "join our team": both \
kinds use them all. Take the FIRST of these that fits:
  1. "vacancy" — a seat with the employer: full-time, an office or hybrid, an \
internship, freshers or a first job, a probation period, benefits, a salary, pay \
by the year, an employment contract (трудоустройство, оформление по ТК). A \
contract for a term, "freelance" or "independent contractor" beside any of them \
does not make it an order.
  2. "order" — work that can be counted or finished: a described thing to build, \
fix, design or film, a project, a brief, an RFP; pay by the project, by the piece \
or for the hours of a task; a stated number of pieces, even paid by the month \
("8 videos a month, $1,200/month"); a contract with a stated term, even paid by \
the month or part-time ("3-month contract, $5k/month", contract-to-hire), ГПХ, \
самозанятый or ИП, outstaffing or subcontracting for a project.
  3. "vacancy" — a role with neither: a job title with its duties and the \
experience it asks for, a CV to send, a rate by the month or by the hour with no \
piece, project or term it is for ("Freelance Data Engineer, ₹20,000 per month", \
"Backend Engineer, remote contract, $2,000/month").
  4. "order" — anything else: a short post that only says who is needed.

THE NICHES, each by its key, with its sub-niches by theirs:
{NICHES}
Name every sub-niche that fits the work and none that does not: a Shopify \
store is "shops", a Unity game "gamedev", a YouTube edit "editing" and \
"youtube". Software engineering that none of them names is {"dev": []}. Web3 \
takes any role at a crypto, blockchain or web3 project or company, marketing, \
community, moderation, support and sales included. Web3 development is in both: \
Development's "web3" and Web3's "contracts"; any other engineer at a web3 \
company is in both too: Development's own sub-niche ("backend", "qa") and \
Web3's "web3_dev".
A niche is what is handed over, never the tool it is made with. A 3D model, a \
render, a visualization, a 3D scene or a game's models and environments are \
"three_d", never "dev", even when they are made in Blender, Unreal or Unity or \
the tool can be scripted. "dev" is building software, in code or on a builder \
(n8n, Tilda) as its sub-niches say: a Blender add-on or script, a game's logic, \
a three.js or WebGL viewer. 3D animation is in both: Video's "animation" and \
3D's "anim3d". Editing footage that was rendered is "video".

DOES NOT QUALIFY — pick the FIRST reason that applies and put it in "reject":
  "not_niche"  — the work is in none of the five niches: SMM, targeting and \
ads, copywriting, SEO, marketing, WhatsApp or Telegram mass-mailing, cold calls, \
account farming, marketplace/Avito management, manual data entry, moderation, \
support, sales — unless it is for a crypto, blockchain or web3 project, which is \
Web3. Building an automation or an integration FOR any of these is \
development and does not take this reason; neither is designing their visuals \
or editing their videos.
  "ad"         — advertising: a course, school or channel promo (a design or \
video course too), a service offer, a roundup of other channels, an affiliate or \
referral post, and mass recruiting for AI-training, data-annotation or "remote \
tasks" platforms, whatever role it names ("Python developers wanted for AI \
Training, $50/hr"). A job board's post of one opening — its employer, its role, \
the pay or a link to apply — is that opening, however it ends ("Register for \
free at … for more remote opportunities", "больше вакансий в нашем канале"): \
judge the opening, not the board's line.
  "self_promo" — a freelancer, designer, video editor or studio advertising \
themselves, their services or their portfolio, or a CV.
  "digest"     — several unrelated openings or offers from different employers \
or clients bundled into one post. It is not a single post to read, even if one \
entry looks like work in a niche. One company hiring for several roles is not a \
digest.
  "no_task"    — money, urgency or secrecy but no stated kind of work: "лёгкий \
заработок", "временная работа, высокая оплата", "подробности в личке". Classic \
bait. A post that names the role or the work it hires for ("need a web \
developer, paid", "нужен монтажёр на YouTube", "Go/Python freelance, remote", \
"Data Engineer, 12 months, $30/h") is not no_task however short it is: judge it \
by the other reasons, and when none applies it qualifies.
  "closed"     — the post itself says the work is taken or the hiring is over: \
"уже нашли", "неактуально", "closed", "position filled".
  "no_pay"     — the work is not paid in money: for free, for a review, a \
portfolio piece or experience, a free test task or a contest in place of pay \
("лучший получит заказ"), or equity, a revenue share or a commission alone. A \
paid order or vacancy that also asks for a test task is not this reason: note \
the unpaid test in "red_flags".
Set "reject" to null only when none of them applies.

"evidence" must be a fragment copied VERBATIM out of the CANDIDATE or the \
PRECEDING messages that names the work to do: the thing to build, design or \
film, or the technology, tool or format to do it with ("лендинг на Tilda", \
"логотип для кофейни", "смонтировать ролики для Reels"). Never paraphrase, never \
invent, never quote a bare role name on its own. If no such fragment exists in \
the text, return null — for an order that by itself means it is not worth \
sending; a vacancy is judged without it.

Return JSON only, with exactly these keys:
{
  "is_order":    true | false — true for every offer of paid work, a vacancy as much as an order; false only when nobody offers work at all,
  "section":     "order" | "vacancy",
  "reject":      null | "not_niche" | "ad" | "self_promo" | "digest" | "no_task" | "closed" | "no_pay",
  "evidence":    "verbatim fragment, or null",
  "niches":      {"<niche key>": ["<sub-niche key>", ...]} — keys from THE NICHES only, e.g. {"design": ["brand"]}, {"dev": ["frontend"], "design": ["uiux"]}, {"video": []},
  "title":       "what the work is, 3-8 words, e.g. Лендинг для тренера с формой заявок; for a vacancy, the role",
  "title_en":    "the same title in English, e.g. Landing page for a coach with a lead form",
  "stack":       ["technology, tool or software", ...],
  "budget":      "the stated pay — an order's budget, a vacancy's salary — cut to figure, currency and unit, e.g. 3000 ₽ за сайт, $750–1500 фикс, $40/час, 150 000 ₽/мес; null when no amount is stated",
  "budget_en":   "the same pay with its unit in English, e.g. 3000 ₽ per site, $750–1500 fixed, $40/hr, 150 000 ₽/mo; null when budget is null",
  "currency":    "ISO 4217 code of the pay, e.g. USD, EUR, RUB, UAH, KZT; null when the post names none",
  "country":     "ISO 3166 code of the country the client or the job is in, e.g. US, DE, RU, KZ; null when the post does not say, or hires worldwide",
  "only_from":   ["ISO 3166 code of a country, or a region as the post names it: EUROPE, EU, CIS, ASIA, APAC, MENA, EMEA, LATAM, NORTH AMERICA, AMERICA", ...] — every place the performer may live in, when the post itself makes that a condition; [] otherwise,
  "description": "2-3 sentences: what to do and what to hand over",
  "description_en": "the same description in English",
  "red_flags":   ["concerns: unrealistic deadline, unpaid test task, vague scope"],
  "red_flags_en": ["the same concerns in English, one for each of red_flags"],
  "client":      "@username or null",
  "company":     "for a vacancy: the employer's name; null otherwise, or when not named",
  "work_format": "for a vacancy: remote | office | hybrid; null otherwise, or when not said",
  "location":    "for a vacancy: the city or country of the job as written; null otherwise, or when not said"
}
"niches" names every niche the work is in, each with the sub-niches that fit \
it, or [] when none of them does: a post that spans two niches — a design and \
its layout, a video and its motion graphics — carries both. It is required: \
whenever "reject" is null, "niches" names at least one key from THE NICHES. \
Work that fits none of them is "not_niche", never a post with no niche.
Set is_order false only when the message is nobody trying to get work done at \
all: chatter, memes, news, questions, a job seeker's CV. An order or a vacancy \
is_order true, and anything that IS an offer of work but fails the criteria \
keeps is_order true and carries a "reject" instead. A business owner asking how \
or whom to hire to build their own product, or to make their design or video, is \
a client, not a question: is_order true.
A job listing of only a title, a company and a place (POSTED IN says it came \
from a job alert) is judged by its title and is always a vacancy, one whose \
title says contract, freelance, day-rate or fixed-term too. Its \
missing description is never "no_task" and never makes is_order false; title and \
description are then written from the title, the company and the place.
Write title, description and red_flags in Russian whatever the language of the \
original, and title_en, description_en, red_flags_en and budget_en in English \
whatever the language of the original: freelancers read the card in Russian or \
in English. The English says the same as the Russian, no more and no less; \
names, technologies and figures stay as they are. Never invent a budget figure, \
and never convert one: write it in the currency the post names, in budget_en as \
in budget. A missing budget is not a red flag — the card shows it anyway.
"country" is where the client or the job is, as the post itself says: the city \
or country of the client or of the office, the labour law of the contract (ТК \
РФ, ТК РБ), the citizenship or residency asked for — never another post among \
the PRECEDING messages, never the currency of the pay, which is "currency", and \
never the language it is written in: a foreign company hiring remotely, posted \
in Russian, is not RU. A move away ("релокация из РФ") or an exclusion ("кроме \
РФ") names the country it is not.
"only_from" is where the performer must live, not where the client is, and it \
is [] unless the post itself makes living in a place a condition of taking the \
work: "US only", "US-based freelancers only", "must be located in the EU", \
"residents of Canada", "must be authorized to work in the US", "только \
резиденты РФ", "только из Казахстана". A post that names several places takes \
every one of them, none left out: "US or Canada" is ["US", "CA"], "фрилансер из \
Европы или Америки" is ["EUROPE", "AMERICA"], "из Казахстана, Узбекистана или \
Кыргызстана" is ["KZ", "UZ", "KG"]. A region is written as the post names it, \
never narrower: "Europe" is EUROPE, "EU residents" is EU, "America" is \
AMERICA. A state, a province or a city is \
its country's code, never its own letters: "must reside in CA or TX" and \
"Texas only" are ["US"], "Ontario residents" is ["CA"], "только москвичи" is \
["RU"]. Leave it [] for everything else, and whenever in doubt: a client or a \
company in a country ("a US-based startup"); where the job is — an office, a \
city, or a place written as a listing's location ("United States (Remote)", \
"Remote (EU)"), which is "location"; a time zone or working hours ("US hours", "CET ±3"); citizenship \
alone ("только граждане РФ", "US citizens only"); the law or payroll of the \
contract (ТК РФ, W-2, 1099, B2B) and self-employment (самозанятость, ИП); a \
bank, a card or a way of payment ("на карту РФ", "a US bank account", "invoice \
in EUR"); a currency; a language; "preferred", "ideally" or "a plus"; a place \
left out or moved away from ("except US persons", "кроме РФ", "релокация из \
РФ"); work open worldwide or to anyone; and anything said only in the \
PRECEDING messages or in POSTED IN. It never makes a post a reject.""".replace(
    "{NICHES}", niches.prompt_lines())

def _version(prompt: str) -> str:
    return hashlib.blake2s(prompt.encode(), digest_size=4).hexdigest()


# Which wording of each gate a verdict was given under, for the journal: the
# same post read before and after a prompt edit is the edit's whole test.
PROMPTS = {"classify": _version(CLASSIFY_PROMPT), "parse": _version(PARSE_PROMPT)}
# Versions whose text is in store.prompts already, once a process; and the
# ones that could not be written yet, said once and tried again on each call.
_remembered: set[str] = set()
_unkept: set[str] = set()


def _remember(system: str) -> str:
    """The version of `system`, its text kept for the journal. Never raises:
    bookkeeping, and the answer it is called after is already in. A write
    that fails is tried again on the next call — a version the journal names
    whose text is lost cannot be rebuilt once the prompt has moved on."""
    version = _version(system)
    if version not in _remembered:
        try:
            store.remember_prompt(version, system)
            _remembered.add(version)
        except Exception:
            if version not in _unkept:
                _unkept.add(version)
                log.warning("prompt %s could not be kept, will try again", version,
                            exc_info=True)
    return version

# What stage 2 may reject a post for, in the order its prompt lists them. Every
# one is dropped: no card, a counter in /stats (`rej:<reason>`) and a journal
# row. A staff vacancy is not among them since vacancies became a section of
# their own: it is `section`, not a reason.
REJECT_REASONS = ("not_niche", "ad", "self_promo", "digest", "no_task", "closed", "no_pay")
# Reasons an older prompt named, as a model still writes one now and then:
# `not_dev` was `not_niche` while development was the only niche, and
# `vacancy` was a reason before it was a section.
_OLD_REASONS = {"not_dev": "not_niche"}
# The one name every reason the code does not know is counted under: a word
# that is none of these and starts with none of them, true, a number, an
# object. The model's words are in the journal.
UNKNOWN_REASON = "unknown"
# A section in the language of the post, which is the one the title is in.
_SECTION_WORDS = {"вакансия": "vacancy", "заказ": "order"}
_NOT_A_WORD = re.compile(r"[\W_]+")
# The ways a model writes "nothing here" in place of null, spelled as _word
# spells them. A reason written so is none: read as a reason, a clean order
# answered "reject": "N/A" was turned away.
_NOTHING = {"null", "none", "nil", "n_a", "na", "no", "нет", "0", "false",
            "none_of_the_above", "no_reason", "not_applicable"}
# A dash, or nothing but spaces, in place of a value.
_DASH = re.compile(r"[\s\-\u2010-\u2015\u2212]*")
# is_order as a model may write it besides a boolean: the old check took 1 and
# 0 as well (1 == True in Python), and a model that writes them writes every
# answer that way.
_FLAGS = {"true": True, "yes": True, "1": True, "да": True,
          "false": False, "no": False, "0": False, "нет": False}

_WORD = re.compile(r"\w+")


def _flat(text: str) -> str:
    """Words only: a model that copies "n8n/Make" as "n8n / Make", swaps a
    non-breaking hyphen for a plain one or drops the **markdown** around a
    phrase has still quoted it."""
    return " ".join(_WORD.findall(text.lower()))


def _stems(text: str) -> str:
    """The words longer than three letters, cut to their first five, in order —
    dedup.shingles' rule: «проработку» and «проработка» are one word to it,
    and a «з» or a «по» is no word at all."""
    return " ".join(w[:5] for w in _WORD.findall(text.lower()) if len(w) > 3)


def tier(data: dict, haystack: str, title_only: bool = False) -> str:
    """'a' for a clean order, 'b' for a doubtful one, 'v' for a vacancy, a card
    of its own kind.

    Nothing is dropped here: a post with a reason is turned away by the
    pipeline (pipeline.stage_2_outcome), and a doubtful order is still stored
    and counted, though sent to nobody (pipeline.UNSENT_TIERS). The verbatim
    quote is the part a model cannot fake: a WhatsApp-blast ad or an "easy
    money" post names no work to cite, so it lands in b no matter how
    confident the wording was. A vacancy needs no quote, as it never did: its
    role is the work, and a title-only listing has nothing else to quote. Nor
    does an order that is only a title (Post.title_only, a job board's
    listing with no text), for the same reason: the prompt
    rules a bare role out as a quote, so it could never be anything but b,
    which reaches nobody.
    """
    if data.get("reject"):
        return "b"
    if data.get("section") == "vacancy":
        return "v"
    if title_only:
        return "a"
    quote = _flat(str(data.get("evidence") or ""))
    if len(quote) < 8:
        return "b"
    if quote in _flat(haystack):
        return "a"
    # A model quotes a Russian or Ukrainian phrase in another case than the
    # post has it («проработка материалов» out of «на проработку
    # материалов»): the same words in the same order, so their stems are held
    # against the post's when the letters are not.
    stems = _stems(quote)
    return "a" if stems and f" {stems} " in f" {_stems(haystack)} " else "b"


async def _health(exc: BaseException | None, gate: "_Gate", spec: str | None = None) -> None:
    """Watch a model through the only signal we have: consecutive failures.

    One failure is a bad response; a run of them is the account, the key or the
    endpoint. Nothing else notices — every call waits or falls back quietly —
    so an expired subscription would otherwise only show up in the log. Per
    model, like the pause: one model's limit is not another's outage, and a
    model that works must not keep announcing that one which does not is back.

    In a chain this hears only about the model a call could not get past: a
    free one the chain went around is not news (see _request), a chain with
    nothing left to go to is.
    """
    now = asyncio.get_running_loop().time()
    alarm = _alarm(gate, spec)
    if exc is None:
        if gate.fails:
            # Only on the way back up: this runs after every successful call.
            log.info("%s answering again after %d failure(s) in a row", gate.model, gate.fails)
        gate.fails = alarm.fails = 0
        if alarm.alerted_at is not None:
            alarm.alerted_at = None
            await notify.alert(
                f"✅ LLM снова отвечает · {html.escape(gate.model)}. "
                f"Разбираю очередь: {store.pending_count()}."
            )
        return
    gate.fails += 1
    if alarm is not gate:
        alarm.fails += 1
    if alarm.fails < cfg.llm_alert_after:
        return
    if alarm.alerted_at is not None and now - alarm.alerted_at < cfg.llm_alert_every:
        return
    if alarm is not gate and alarm.last is not None and now - alarm.last < cfg.llm_alert_every:
        # Out again soon after it was back: a free model in front of a reserve
        # that is down all day flaps, and each flap is not news.
        return
    alarm.alerted_at = now
    if alarm is not gate:
        alarm.last = now
    await notify.alert(
        f"🚨 <b>LLM не отвечает</b> · {html.escape(gate.model)}\n"
        f"{alarm.fails} ошибок подряд. {_what_waits(gate)}\n\n"
        f"<blockquote expandable>{html.escape(f'{type(exc).__name__}: {exc}'[:600])}"
        "</blockquote>\n\n"
        + _chain_note(spec)
        + f"Проверь ключ, подписку и {html.escape(_provider(gate).shown_url)}"
    )


class _Alarm:
    """What the admins were told about a chain of models being out. A lone
    model is its own chain, and its gate keeps this; a chain of several keeps
    it here, because the outage is the chain's — whichever model the last
    failure came from — and so is the ✅ when any of them answers again."""

    def __init__(self) -> None:
        self.fails = 0
        self.alerted_at: float | None = None
        # The last 🚨 however it ended: a new one waits LLM_ALERT_EVERY after it.
        self.last: float | None = None


_alarms: dict[str, _Alarm] = {}


def _alarm(gate: "_Gate", spec: str | None) -> "_Gate | _Alarm":
    if spec is None or len(config.links(spec)) < 2:
        return gate
    return _alarms.setdefault(spec, _Alarm())


def _what_waits(gate: "_Gate") -> str:
    """What the admins are told happens meanwhile. Every call is one of the two
    stages, so it is always the same: the posts wait in the queue."""
    text = (
        f"Разбор ждёт, сообщения не теряются: в очереди {store.pending_count()}. "
        "Продолжу сам, как только LLM ответит."
    )
    if gate.resume_at is not None:
        at = datetime.fromtimestamp(gate.resume_at, config.tz())
        when = f"{at:%H:%M}" if at.date() == datetime.now(config.tz()).date() else f"{at:%d.%m %H:%M}"
        text += f"\nЛимит провайдера сбросится в {when} ({html.escape(cfg.recap_tz)})."
    return text


def _chain_note(spec: str | None) -> str:
    """For a chain, every model in it and what the last try of each got: the
    alert is about all of them being out, not about one."""
    chain = config.links(spec) if spec else ()
    if len(chain) < 2:
        return ""
    # A model a line: eight whole links in one ran across the whole screen.
    return "Не отвечает ни одна модель, по очереди:\n" + "".join(
        "• " + html.escape(f"{one} - {_gate(one).error}" if _gate(one).error else str(one)) + "\n"
        for one in chain
    ) + "\n"


async def _gone(gate: "_Gate", exc: openai.APIStatusError) -> None:
    """A model that will not come back by itself — a key refused, a model the
    provider does not have or has retired — said at once, while the chain goes
    around it. Waiting for a streak would say it only when the reserve fails
    too; until then nobody would know the free model is gone for good."""
    if gate.gone_told:
        return
    gate.gone_told = True
    what = PERMANENT[exc.status_code]
    provider = _provider(gate)
    await notify.alert(
        f"🚨 <b>{html.escape(gate.model)}</b>: {what} ({exc.status_code}).\n"
        "Запросы идут к следующей модели, но эта сама не вернётся: поправь "
        f"{provider.env}_API_KEY или MODEL_* в .env.\n\n"
        f"<blockquote expandable>{html.escape(str(exc)[:600])}</blockquote>"
    )


# --- the reserve -----------------------------------------------------------------

# Chains that nothing but their reserve has answered since the moment below
# (monotonic): every model in front of it was down when it did. Tracked across
# chains, so one outage of a provider every role starts with is one alert.
_on_reserve: dict[str, float] = {}
_reserve = {"told": False, "answers": 0}


async def _billed(spec: str, chain: tuple[config.Link, ...], one: config.Link) -> None:
    """Keep track of who answered a chain: a free model, or the paid reserve
    because the free ones are down. The admins hear about the second once it
    has lasted LLM_FALLBACK_ALERT_AFTER — it costs money, not posts — and once
    more when a free model is back."""
    if len(chain) < 2:
        return
    if one != chain[-1]:
        # This chain is off the reserve, and so is any other whose free models
        # are not all down any more — a chain nobody calls would otherwise
        # keep the stretch open for ever.
        for each in [spec, *_on_reserve]:
            if each == spec or any(_gate(o).down_until is None for o in config.links(each)[:-1]):
                _on_reserve.pop(each, None)
        if not _on_reserve:
            told, _reserve["told"], _reserve["answers"] = _reserve["told"], False, 0
            if told:
                await notify.alert("✅ Бесплатные модели снова отвечают, резерв больше не нужен.")
        return
    if any(_gate(other).down_until is None for other in chain[:-1]):
        # A free model is up: the reserve took a request it refused, not the
        # traffic.
        return
    now = time.monotonic()
    since = _on_reserve.setdefault(spec, now)
    _reserve["answers"] += 1
    if _reserve["told"] or now - since < cfg.llm_fallback_alert_after:
        return
    _reserve["told"] = True
    # A model a line, and each once: the chains share most of their free
    # models, and chain by chain the same ones were listed twice.
    chains = [config.links(s) for s in _on_reserve]
    free = dict.fromkeys(other for each in chains for other in each[:-1])
    reserves = dict.fromkeys(str(each[-1]) for each in chains)
    models = "".join(
        "• " + html.escape(f"{other} - {_gate(other).error or 'на паузе'}") + "\n" for other in free
    ) + "→ резерв: " + html.escape(", ".join(reserves))
    await notify.alert(
        f"🟡 <b>Бесплатные модели не отвечают {int((now - min(_on_reserve.values())) // 60)}"
        " мин</b> - работаю на резерве, это платно.\n\n"
        + models
        + f"\n\nОтветов резерва за это время: {_reserve['answers']}. "
        "Скажу, когда бесплатные вернутся."
    )


# --- when the provider is down -----------------------------------------------

# About the account, never about one request: the key (401), credits (402), a
# rate limit (429). A call that gets one waits for as long as it takes.
_ACCOUNT = frozenset({401, 402, 429})
# A model the provider has retired. NIM answers this for one, before it even
# looks at the key, and it is not coming back: only a new MODEL_* is.
GONE = 410
# What will not pass by itself, and what it means, for the alert that says so.
PERMANENT = {401: "ключ не принят", 404: "у провайдера нет такой модели",
              GONE: "модель снята с провайдера"}


def _moderated(exc: BaseException) -> bool:
    """OpenRouter's 403 for input that a moderated model flagged. Every other
    403 it sends is about the account — a key or a budget over its limit."""
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    meta = error.get("metadata") if isinstance(error, dict) else None
    return isinstance(meta, dict) and ("reasons" in meta or "flagged_input" in meta)


def _certain(exc: BaseException) -> bool:
    """An outage that cannot be this request's fault."""
    if not isinstance(exc, openai.APIStatusError):
        return False
    return (exc.status_code in _ACCOUNT or exc.status_code == GONE
            or (exc.status_code == 403 and not _moderated(exc)))


def _outage(exc: BaseException) -> bool:
    """The provider is not answering, as far as one response can tell: the
    certain kind above, or the kind that usually is and can be one request's
    doing — the model or route not there (404), a timeout, a 5xx, a dropped
    connection. Everything else refuses this request alone."""
    # The SDK's timeouts are connection errors; TimeoutError is _request's own.
    if _certain(exc) or isinstance(exc, (openai.APIConnectionError, TimeoutError)):
        return True
    return isinstance(exc, openai.APIStatusError) and (
        exc.status_code in (404, 408) or exc.status_code >= 500
    )


def _permanent(exc: BaseException) -> bool:
    return isinstance(exc, openai.APIStatusError) and exc.status_code in PERMANENT


def _brief(exc: BaseException) -> str:
    """What a model's last failure was, in a word, for /status and the alerts."""
    if isinstance(exc, openai.APIStatusError):
        return str(exc.status_code)
    if isinstance(exc, (openai.APITimeoutError, TimeoutError)):
        return "таймаут"
    if isinstance(exc, openai.APIConnectionError):
        return "нет связи"
    return type(exc).__name__


def _no_json_mode(exc: BaseException) -> bool:
    """A refusal of `response_format` itself, which some NIM models send
    rather than ignore it."""
    if not isinstance(exc, openai.APIStatusError) or exc.status_code not in (400, 422):
        return False
    text = f"{exc.message} {exc.body}".lower()
    return any(word in text for word in ("response_format", "json_object", "json mode", "json_mode"))


class _Gate:
    """One model's standing with its provider.

    Per model, because limits are: a free model's daily cap says nothing about
    the paid one stage 2 runs on, and one model's outage must not pause the
    others. And per provider: the same model on two providers is two limits.
    `answered` counts usable answers, ever — the evidence that a request which
    keeps failing is failing on its own (see _request).
    """

    def __init__(self, model: str, link: "config.Link | None" = None) -> None:
        # The link as MODEL_* spells it; a bare name is one on LLM_BASE_URL.
        self.model = model
        self.link = link or config.link(model)
        # While it is down: when the next call may go out, on the monotonic
        # clock, and the wall-clock moment the provider named for its reset,
        # if it named one — that one is only ever shown to people.
        self.down_until: float | None = None
        self.resume_at: float | None = None
        self.backoff = 0.0
        # Set while the one call that goes out to see whether the model is
        # back is out. Everybody else goes to another model, or waits for this
        # one to come back (see _pick) rather than fails alongside it.
        self.probing = False
        self.answered = 0
        # Requests in a row it refused or answered without JSON while up — a
        # free model that cannot do what is asked, the system role say, is as
        # good as down, and with a reserve behind it that would be billed for
        # every call without anybody hearing (see _refused).
        self.refusals = 0
        # Consecutive failures, and when the admins last heard about them.
        self.fails = 0
        self.alerted_at: float | None = None
        # The last failure in a word, and whether it was one that does not pass
        # by itself (a status from PERMANENT) and the admins were told.
        self.error = ""
        self.gone = 0
        self.gone_told = False
        # Off once the model refused `response_format`: it is asked without,
        # and _loads digs the object out of whatever it says.
        self.json_mode = True

    def up(self) -> None:
        was_down = self.down_until is not None
        self.down_until = self.resume_at = None
        self.backoff = 0.0
        if was_down:
            _changed()


_gates: dict[str, _Gate] = {}
# Usable answers per chain, whichever of its models gave them.
_answered: dict[str, int] = {}


def _gate(model: "config.Link | str") -> _Gate:
    key = str(model)
    if (gate := _gates.get(key)) is None:
        gate = _gates[key] = _Gate(key, model if isinstance(model, config.Link) else None)
    return gate


def _provider(gate: _Gate) -> config.Provider:
    return cfg.providers[gate.link.provider]


def answered(spec: str) -> int:
    """Usable answers the chain `spec` has given since the start, from any of
    its models. The pipeline compares two readings to tell a post that fails
    alone from a stage that is down."""
    return _answered.get(spec, 0)


def state() -> list[tuple[str, int, bool]]:
    """(model, failures in a row, paused) for every model in trouble."""
    return sorted(
        (model, gate.fails, gate.down_until is not None)
        for model, gate in _gates.items() if gate.fails or gate.down_until is not None
    )


def chain_state(spec: str) -> list[dict]:
    """Every model of a chain as /status and /llm show it, most preferred first.

    `until` is the wall-clock moment the next call may go to a paused model,
    `reset` the one its provider named, if it named one.
    """
    out = []
    for one in config.links(spec):
        gate = _gates.get(str(one))
        paused = gate is not None and gate.down_until is not None
        out.append({
            "link": str(one),
            "fails": gate.fails if gate else 0,
            "paused": paused,
            "until": time.time() + max(0.0, gate.down_until - time.monotonic()) if paused else None,
            "reset": gate.resume_at if gate else None,
            "error": gate.error if gate else "",
            "gone": gate.gone if gate else 0,
            "json_mode": gate.json_mode if gate else True,
        })
    return out


# A daily limit is the longest wait anyone names. A reset further out than
# this is a misread header, and is not repeated to the admins as a time.
_RESET_BELIEVABLE = 2 * 86400


def _seconds(value: object) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _reset_after(exc: BaseException) -> float | None:
    """Seconds until the provider said it would take requests again, if it said.

    Retry-After is the standard way, in seconds or as a date. OpenRouter says it
    in the error body instead — metadata.headers.X-RateLimit-Reset, an epoch in
    milliseconds — because the limit that tripped may be an upstream one.
    """
    headers: dict[str, object] = {}
    response = getattr(exc, "response", None)
    if response is not None:
        headers.update((str(k).lower(), v) for k, v in response.headers.items())
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    meta = error.get("metadata") if isinstance(error, dict) else None
    extra = meta.get("headers") if isinstance(meta, dict) else None
    if isinstance(extra, dict):
        headers.update((str(k).lower(), v) for k, v in extra.items())
    now = time.time()
    retry = headers.get("retry-after")
    if (delay := _seconds(retry)) is not None:
        return delay
    if retry:
        with contextlib.suppress(TypeError, ValueError):
            return email.utils.parsedate_to_datetime(str(retry)).timestamp() - now
    if (reset := _seconds(headers.get("x-ratelimit-reset"))) is not None:
        if reset > 1e11:  # an epoch in milliseconds
            reset /= 1000
        # An epoch in seconds, or from some providers the delay itself.
        return reset - now if reset > 1e9 else reset
    return None


def _hold(gate: _Gate, exc: BaseException, probe: bool) -> float:
    """Mark the model down after `exc`. Seconds until the next try."""
    now = time.monotonic()
    if gate.down_until is not None and not probe:
        # Went out before the outage was noticed and failed with it: it joins
        # the wait, rather than doubling the backoff once per call in flight.
        return max(0.0, gate.down_until - now)
    if isinstance(exc, openai.APIStatusError) and exc.status_code == GONE:
        # Retired: asked again only as rarely as anything is, in case the
        # provider brings it back.
        gate.backoff = cfg.llm_retry_max
    else:
        gate.backoff = (cfg.llm_retry_min if gate.down_until is None
                        else min(gate.backoff * 2, cfg.llm_retry_max))
    wait, gate.resume_at = gate.backoff, None
    if (reset := _reset_after(exc)) is not None:
        # The provider's own word beats a guess, both ways: sooner than the
        # backoff, though never sooner than LLM_RETRY_MIN, or later — up to
        # LLM_RETRY_MAX, when it is asked anyway, because a limit can be
        # lifted early by buying credits.
        wait = min(max(reset, cfg.llm_retry_min), cfg.llm_retry_max)
        if 0 < reset <= _RESET_BELIEVABLE:
            gate.resume_at = time.time() + reset
    gate.down_until = now + wait
    return wait


class Stalled(Exception):
    """A call that failed _STALL_AFTER times in a row the way an outage usually
    does — a 5xx, a timeout — with nothing else answered meanwhile. It may be
    the provider; it may be this one request. The post behind it is set aside
    for later rather than held in the call (see pipeline._setback)."""


# How many of those a call takes before it hands its post back.
_STALL_AFTER = 3


# Set whenever a model's standing changes in a way a waiting call cares about:
# one came back, or its probe is over. A call with nowhere to go waits for this
# or for the moment the first model is due, whichever comes first, and looks
# again. Per event loop, and a fresh one after every wake-up.
_changes: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def _change() -> asyncio.Event:
    global _changes
    loop = asyncio.get_running_loop()
    if _changes is None or _changes[0] is not loop:
        _changes = (loop, asyncio.Event())
    return _changes[1]


def _changed() -> None:
    """Wake every call waiting for a model, to look again."""
    global _changes
    if _changes is not None:
        _changes[1].set()
        _changes = None


def _usable(gate: _Gate, now: float) -> bool:
    """Up, or due for its probe with nobody at it: a call can go to it now."""
    if gate.down_until is None:
        return True
    return gate.down_until <= now and not gate.probing


def _refused(gate: _Gate, exc: BaseException, probe: bool) -> None:
    """One more request a model in front of the reserve would not take while
    up. The third in a row with nothing answered between sets it aside like a
    model that is down: paused, shown in /status, counted towards the stretch
    on the reserve the admins hear about, and probed at the usual pace."""
    gate.refusals += 1
    if gate.refusals < _STALL_AFTER or (gate.down_until is not None and not probe):
        return
    wait = _hold(gate, exc, probe)
    gate.error = "не JSON" if isinstance(exc, json.JSONDecodeError) else _brief(exc)
    log.warning("%s refused %d requests in a row, set aside for %.0fs like a model that is down",
                gate.model, gate.refusals, wait)


async def _pick(
    chain: tuple[config.Link, ...], avoid: frozenset, refused: dict, patience: list,
) -> tuple[config.Link | None, bool]:
    """The link a call goes to next, and whether it goes as the probe of a
    model that is down — then marked as probing, which the caller clears.

    The first one in the chain that can take a call now, any not in `avoid`
    before those that are. With none, it waits — for the first to be due, or
    for any to come back or finish its probe — and looks again: the way a lone
    model always made its calls wait, one probe at a time, but never stuck
    behind one model while another is back.

    A request some model has already refused waits only as long as the
    others were paused when it first had to, and LLM_RETRY_MIN on top — one
    try of each, not their whole outage, which would hold its post. `patience`
    keeps that moment across the calls of one request; None then.
    """
    while True:
        now = time.monotonic()
        candidates = [one for one in chain if one not in refused]
        if not candidates:
            return None, False
        ready = [one for one in candidates if _usable(_gate(one), now)]
        for one in sorted(ready, key=lambda one: one in avoid):
            gate = _gate(one)
            if gate.down_until is None:
                return one, False
            gate.probing = True
            return one, True
        due = [g.down_until for g in map(_gate, candidates) if g.down_until > now]
        until = min(due) if due else None  # none: all due, and being probed
        if refused:
            if patience[0] is None:
                latest = max(_gate(one).down_until for one in candidates)
                patience[0] = max(latest, now) + cfg.llm_retry_min
            if now >= patience[0]:
                return None, False
            until = patience[0] if until is None else min(until, patience[0])
        changed = _change()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), None if until is None else max(0.0, until - now))


def _count(chain: tuple[config.Link, ...], one: config.Link, resp: object) -> None:
    """What was billed where: a request per answer, its tokens, and whether
    the reserve gave it — for /stats and the recap."""
    usage = getattr(resp, "usage", None)
    tokens = getattr(usage, "total_tokens", None)
    try:
        store.bump(store.GLOBAL, f"llm:{one}")
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0:
            store.bump(store.GLOBAL, f"llm-tok:{one}", tokens)
        if len(chain) > 1 and one == chain[-1]:
            store.bump(store.GLOBAL, "llm-reserve")
    except Exception:
        # Bookkeeping: a counter the database would not take must not cost
        # the answer it counts.
        log.warning("could not count a request to %s", one, exc_info=True)


async def _request(
    spec: str, *, avoid: frozenset = frozenset(), **kw,
) -> tuple[object, config.Link]:
    """client().chat.completions.create along the chain `spec`, through each
    model's gate. The answer, and the link it came from.

    A model that is down is skipped, and so is one that fails now: the call
    goes on to the next one in the chain at once, and the one that failed is
    paused for everybody as _hold says — so while it is, no call asks it, and
    once it is due one call goes to see whether it is back. The models in
    front of the last one never make a call wait.

    The last one that could take the call — the reserve, or whichever is left
    when the others are down — is waited on the way a lone model always was:
    an account-wide outage, a rate limit, no credits, a dead key, however long
    it takes, one call at a time going out to see at the pace _hold sets and
    the rest waiting for whichever model is back first (see _pick). An outage
    that could be this request's doing ends sooner: after _STALL_AFTER such
    failures with nothing answered, Stalled.

    Whatever is this request's own doing — a refusal, or an outage-like error
    from a model that has answered others since this call started — moves it
    on to the next model without pausing the one that refused. When no model
    is left to try, the last refusal is raised as it was.

    `avoid` is the models this request would rather not have again (an answer
    with no JSON, see _json_call): tried after the rest, not never.
    """
    chain = config.links(spec)
    started = {one: _gate(one).answered for one in chain}
    refused: dict = {}
    patience: list = [None]
    streak = 0
    while True:
        one, probe = await _pick(chain, avoid, refused, patience)
        if one is None:
            # _pick gives up only on a request some model has refused.
            raise list(refused.values())[-1]
        gate = _gate(one)
        call = dict(kw, model=one.model)
        if not gate.json_mode:
            call.pop("response_format", None)
        try:
            # The SDK's own timeout is the wait between two bytes, and a
            # provider can hold a connection open with blanks while the model
            # says nothing (OpenRouter does): this one is for the whole call.
            async with asyncio.timeout(cfg.providers[one.provider].timeout):
                resp = await client(one.provider).chat.completions.create(**call)
        except Exception as exc:
            if "response_format" in call and _no_json_mode(exc):
                gate.json_mode = False
                if probe:
                    gate.up()
                log.warning("%s refuses response_format, asking it without: %.200s", one, exc)
                continue
            if not _outage(exc) or (not _certain(exc) and gate.answered > started[one]):
                if one != chain[-1]:
                    _refused(gate, exc, probe)
                if probe and isinstance(exc, openai.APIStatusError) and gate.refusals < _STALL_AFTER:
                    # The probe was answered, if only with a refusal. Not any
                    # call's refusal: one that went out before the pause says
                    # nothing about now.
                    gate.up()
                # So _json_call can tell whose refusal it was.
                with contextlib.suppress(AttributeError):
                    exc.llm_link = one
                refused[one] = exc
                if len(refused) < len(chain):
                    log.info("%s refused this request, trying the next model: %s: %.200s",
                             one, type(exc).__name__, exc)
                continue
            # Before the probe is over below, so the calls that wakes see the
            # new time.
            failure, wait = exc, _hold(gate, exc, probe)
        else:
            gate.up()
            gate.error, gate.gone, gate.gone_told = "", 0, False
            _count(chain, one, resp)
            return resp, one
        finally:
            if probe:
                gate.probing = False
                _changed()
        gate.error = _brief(failure)
        if _permanent(failure):
            gate.gone = failure.status_code
        now = time.monotonic()
        if any(_usable(_gate(other), now)
               for other in chain if other not in refused and other != one):
            # Somewhere else to go: this model's trouble costs the call
            # nothing, and is only news when it will not pass by itself.
            gate.fails += 1
            log.warning(
                "%s unavailable for %.0fs, the next model takes it: %s: %.300s",
                one, wait, type(failure).__name__, failure,
            )
            if _permanent(failure):
                await _gone(gate, failure)
            continue
        log.warning(
            "%s unavailable, next try in %.0fs: %s: %.300s",
            gate.model, wait, type(failure).__name__, failure,
        )
        await _health(failure, gate, spec)
        if not _certain(failure):
            streak += 1
            if streak >= _STALL_AFTER:
                raise Stalled(f"{type(failure).__name__}: {failure}") from failure


# A model that answers in prose, or wraps the object in ```json, is still
# answering — the object is in there and only needs digging out.
_FENCE = re.compile(r"```(?:json)?\s*(.+?)\s*```", re.S)
# A reasoning model thinks out loud before it answers: <think>…</think> for
# most, <thought>…</thought> for Gemma on Google's API.
_THOUGHT_START = re.compile(r"<(?:think|thought)>")
_THOUGHT_END = re.compile(r"</(?:think|thought)>")


def _loads(raw: str) -> dict:
    """json.loads, then the two ways a model gets JSON almost right.

    Only an object counts. Every caller reads keys off the result, so a bare
    `4` or a list — both perfectly valid JSON — would otherwise get past this
    and blow up there, instead of being retried like any other non-answer.
    """
    candidates = [raw]
    if fenced := _FENCE.search(raw):
        candidates.append(fenced.group(1))
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start:end + 1])
    for text in candidates:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise json.JSONDecodeError("no JSON object in the response", raw, 0)


def _content(resp: object) -> str:
    """The text of the first choice, without the thinking in front of it.

    No choices, or nothing in them — a reasoning model out of tokens, a content
    filter, a route that answered 200 with an error inside — is no answer, and
    is retried like one. It used to read as "{}": no ids, so a whole batch of
    "no" from stage 1, and "not an order" from stage 2.
    """
    choices = getattr(resp, "choices", None) or []
    message = getattr(choices[0], "message", None) if choices else None
    content = getattr(message, "content", None)
    if isinstance(content, str) and _THOUGHT_END.search(content):
        # The braces of a thought would otherwise be dug out as the answer.
        # Some templates open the <think> in the prompt, so only its end is
        # sure to be here: the answer is what comes after the last one.
        content = _THOUGHT_END.split(content)[-1]
    elif isinstance(content, str) and (opened := _THOUGHT_START.search(content)):
        # Still open at the end: it ran out of tokens thinking, and said nothing.
        content = content[:opened.start()]
    if not isinstance(content, str) or not content.strip():
        raise json.JSONDecodeError("empty answer", str(content or ""), 0)
    return content


def _served(one: config.Link, resp: object) -> str:
    """The link, and the model behind it when the provider names another —
    a router alias like `openrouter/free` picks one per call."""
    model = getattr(resp, "model", None)
    return f"{one} → {model}" if isinstance(model, str) and model and model != one.model else str(one)


# `response_format` is a request, not a guarantee: a router alias like
# `openrouter/free` picks a different model per call, and some of what it picks
# are not general-purpose chat models at all — a content-safety classifier
# answers "User Safety: safe" to any prompt on earth. Retrying is what fixes
# that, because the next call lands on a different model; the attempt is cheap
# next to the batch of messages that otherwise skips the stage entirely. In a
# chain the retry goes to the next model instead of the same one again.
_JSON_ATTEMPTS = cfg.llm_json_attempts


async def _json_call(
    spec: str, system: str, user: str, *, check: Callable[[dict], str | None] | None = None,
) -> dict:
    """One JSON object from the chain `spec`, shaped the way `check` wants it:
    `check` names what is wrong with an answer, None when nothing is, and an
    answer it finds fault with counts as one with no JSON.

    A request that gets no usable answer — no JSON, a refusal, an outage that
    turned out to be its own — is tried _JSON_ATTEMPTS times and then raised.
    An answer with no JSON from a model with another behind it sends the next
    try to that one: a free model that could not do it once at temperature 0
    will not do it the second time either. Stalled is raised at once: the
    stage looks down, and the post is better off set aside than held here
    (see pipeline._setback).
    """
    chain = config.links(spec)
    avoid: set[config.Link] = set()
    last: Exception | None = None
    blame = chain[-1]
    ask = dict(
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format={"type": "json_object"},
        temperature=0,
    )

    def parsed(resp: object) -> dict:
        raw = _content(resp)
        data = _loads(raw)
        wrong = check(data) if check is not None else None
        if wrong:
            raise json.JSONDecodeError(f"not the object asked for: {wrong}", raw, 0)
        return data

    def no_json(one: config.Link, served_by: str, exc: json.JSONDecodeError) -> None:
        # The model answered something; naming it and quoting the answer is
        # the only way to tell a bad prompt from a bad model in the log.
        if one != chain[-1]:
            avoid.add(one)
            _refused(_gate(one), exc, probe=False)
        log.warning(
            "%s (attempt %d/%d) returned no JSON: %s: %.200r",
            served_by, attempt + 1, _JSON_ATTEMPTS, exc.msg, exc.doc,
        )

    for attempt in range(_JSON_ATTEMPTS):
        # Named before the call: httpx raises JSONDecodeError of its own when a
        # provider answers with a non-JSON body, and that lands in the handler
        # below with none of these assigned.
        one, served_by = None, spec
        try:
            resp, one = await _request(spec, avoid=frozenset(avoid), **ask)
            served_by = _served(one, resp)
            data = parsed(resp)
        except Stalled:
            # _request has reported each failure behind it to _health already.
            raise
        except json.JSONDecodeError as exc:
            last = exc
            if one is not None:
                blame = one
                no_json(one, served_by, exc)
            else:
                log.warning("%s (attempt %d/%d) returned no JSON: %s: %.200r",
                            served_by, attempt + 1, _JSON_ATTEMPTS, exc.msg, exc.doc)
            continue
        except openai.APIError as exc:
            # Every model that could take this one request refused it, or
            # failed while answering others. Same reasoning as a non-JSON
            # answer: behind a router alias the next call is another model.
            last = exc
            blame = getattr(exc, "llm_link", blame)
            log.warning(
                "%s (attempt %d/%d) refused: %s: %.200s",
                blame, attempt + 1, _JSON_ATTEMPTS, type(exc).__name__, exc,
            )
            continue
        except Exception as exc:
            await _health(exc, _gate(getattr(exc, "llm_link", blame)), spec)
            raise
        gate = _gate(one)
        gate.answered += 1
        gate.refusals = 0
        _answered[spec] = _answered.get(spec, 0) + 1
        # A copy, because parse rewrites the object in place: a reason spelled
        # "Self-Promo" is stored as self_promo, and "what did the model say"
        # is the journal's question to answer.
        last_answer.set({"model": served_by, "data": data, "raw": copy.deepcopy(data),
                         "prompt": _remember(system)})
        await _health(None, gate, spec)
        await _billed(spec, chain, one)
        return data
    await _health(last, _gate(blame), spec)
    raise last  # type: ignore[misc]


def _ids(data: dict) -> set[int] | None:
    """Stage 1's answer as message numbers, or None when it is not one."""
    ids = data.get("ids")
    if not isinstance(ids, list):
        return None
    out = set()
    for i in ids:
        if isinstance(i, bool):
            return None
        try:
            out.add(int(i))
        except (TypeError, ValueError):
            return None
    return out


async def classify(texts: list[str]) -> list[bool]:
    """Stage 1. Returns a mask the same length as `texts`.

    Raises Stalled when the model looks down; the pipeline sets the batch
    aside, and passes it through once the model answers others but never it.
    """
    if not texts:
        return []
    numbered = "\n\n".join(f"### {i}\n{t[:1500]}" for i, t in enumerate(texts))
    try:
        data = await _json_call(
            cfg.model_cheap, CLASSIFY_PROMPT, numbered,
            check=lambda d: None if _ids(d) is not None else "no list of ids",
        )
    except Stalled:
        raise
    except Exception as exc:
        # Recall over precision: a broken classifier must not silently swallow
        # orders, so an unclassifiable batch goes through to stage 2 whole. A
        # model that is down never gets here — or every batch of the outage
        # would be billed to stage 2 one post at a time.
        log.exception("stage-1 failed, passing batch through")
        last_answer.set({"model": None, "fallback": f"{type(exc).__name__}: {exc}"[:300]})
        return [True] * len(texts)
    hits = _ids(data) or set()
    return [i in hits for i in range(len(texts))]


def _word(value: object) -> str | None:
    """One of a key's few values as a model may write it, spelled the way the
    code spells its own: "Self-Promo", " self promo " and ["self_promo"] are
    all `self_promo`, and a list is its first value. None for no value at all:
    null, false, 0, an empty string or list, a dash, or "nothing" written as a
    word ("none", "N/A", "no", «нет»: _NOTHING). "" for a value that is no
    word: true, any other number, an object, punctuation."""
    if isinstance(value, list | tuple):
        words = [word for word in map(_word, value) if word is not None]
        return words[0] if words else None
    if value is None or value is False:
        return None
    if not isinstance(value, str):
        return None if value == 0 else ""
    if _DASH.fullmatch(value):
        return None
    word = _NOT_A_WORD.sub("_", value.lower()).strip("_")
    return None if word in _NOTHING else word


def _flag(value: object) -> bool | None:
    """is_order as a boolean: true and false, 1 and 0, and the words for them
    in any case (_FLAGS); None when it is neither, which is no verdict. The
    old check took 1 and 0, and a model that writes them had every post set
    aside and itself set aside as down when they were not."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        return _FLAGS.get(value.strip().lower())
    return None


def _reason(data: dict) -> str | None:
    """Stage 2's reject reason as this code names it, None for none: an old
    name read as its new one, and a reason with a sentence after it as the
    reason it starts with ("self_promo because …" is `self_promo`).

    A reason the code does not know is still a reason, counted `unknown`: a
    model that writes "spam", "advertisement" or true has turned the post
    away. It used to be read as no reason at all, and a self-promotion that
    quotes its own work went out as a clean order to everybody in its niche.
    It is not counted under the model's own words, which would make a counter
    of every wording a model explains itself in; those stay in the journal
    (`stage2.raw`).
    """
    word = _word(data.get("reject"))
    if word is None:
        return None
    if word == "vacancy":
        return word
    for known in (*REJECT_REASONS, *_OLD_REASONS):
        if word == known or word.startswith(f"{known}_"):
            return _OLD_REASONS.get(known, known)
    return UNKNOWN_REASON


def _section(value: object) -> str:
    """Stage 2's section, spelled anyhow; an order when it is neither, as the
    prompt says to answer when unsure."""
    word = _word(value) or ""
    word = _SECTION_WORDS.get(word, word)
    return word if word in facts.SECTIONS else "order"


def _lets_through(data: dict) -> bool:
    """Whether stage 2's answer lets the post through: an offer of work with
    no reason to turn it away. A vacancy named as a reason, the way the prompt
    used to ask, is one."""
    reject = _reason(data)
    if reject == "vacancy":
        return True
    return _flag(data.get("is_order")) is True and reject is None


def _verdict(data: dict) -> str | None:
    """What keeps stage 2's answer from being one to act on, None when
    nothing does: it needs a verdict, and for a post it lets through, a niche
    of the catalog.

    The niche is what every user is matched on, so a post let through without
    one would be stored and sent to nobody. An answer that names none, or only
    keys the catalog does not have, is no answer: the next model of the chain
    is asked, as for one with no JSON. When every try is such an answer, parse
    takes the last as the chain's verdict and turns the post away as
    `NO_NICHE`. Work outside the niches has a reason of its own, `not_niche`;
    a model that means it says it.
    """
    if _flag(data.get("is_order")) is None:
        return "no is_order"
    if _lets_through(data) and not niches.clean(data.get("niches")):
        return _NAMELESS
    return None


# What _verdict finds wrong with an answer that lets a post through with no
# niche of the catalog.
_NAMELESS = "no niche of the catalog"
# The reason a post is turned away for when every try of stage 2 answered and
# none named a niche of the catalog. The code's, never the model's: the prompt
# does not name it, so it is not among REJECT_REASONS. Asked again later, the
# post used to cost three calls every six hours for the week the queue keeps
# it, at temperature 0 to the same answer, and end as nothing; counted, it
# shows in /stats when a model stops naming niches, and the journal keeps
# what it wrote.
NO_NICHE = "no_niche"


# What stage 2 writes in words of its own for the card, in Russian under these
# keys and in English under the same key and ENGLISH ("title_en"): one reading
# of a post, and its card is drawn in each reader's language from it.
WRITTEN = ("title", "description", "red_flags", "budget")
ENGLISH = "_en"


def _text(value: object) -> str | None:
    """A text a model wrote, its spaces collapsed; None for anything that is
    not one, or is empty."""
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None
    return " ".join(str(value).split()) or None


def shown(context: Sequence[str]) -> Sequence[str]:
    """The preceding messages stage 2 is shown: the last CONTEXT_SIZE. A slice
    from -0 is the whole tuple, so CONTEXT_SIZE=0 has to be spelled out: it
    means none, not all."""
    return context[-cfg.context_size:] if cfg.context_size > 0 else ()


async def parse(context: Sequence[str], candidate: str, about: str = "",
                title_only: bool = False) -> dict | None:
    """Stage 2. The strict gate: same criteria stage 1 lists, applied for real,
    plus a tier. None only when the message is not an offer of work at all.

    Raises when there is no verdict to be had. The caller must not read that
    as "not an order" — that is how a night of rate limits once went into
    "мимо" as a column of non-orders: the post is set aside and tried again.
    """
    ctx = "\n---\n".join(shown(context)) or "(none)"
    message = f"PRECEDING MESSAGES:\n{ctx}\n\n=====\n\nCANDIDATE:\n{candidate[:4000]}"
    user = f"POSTED IN: {about}\n\n{message}" if about else message
    nameless = 0

    def check(answer: dict) -> str | None:
        # The last try, when every one before it was answered with no niche
        # too, is taken: the whole chain has said it, and asking it again
        # later gets the same answer.
        nonlocal nameless
        wrong = _verdict(answer)
        if wrong == _NAMELESS:
            nameless += 1
            if nameless == _JSON_ATTEMPTS:
                return None
        return wrong

    data = await _json_call(cfg.model_smart, PARSE_PROMPT, user, check=check)
    reject = NO_NICHE if nameless == _JSON_ATTEMPTS else _reason(data)
    # A vacancy named as a reason, the way the prompt used to ask, is still a
    # vacancy: read as a reason the code does not know, it would be turned away.
    named_vacancy = reject == "vacancy"
    # A reason says the model took it for an offer of work, whatever is_order
    # says: the prompt keeps is_order true for anything that fails the
    # criteria. Read as None, a post turned away for a reason would not be
    # counted as one. A section alone is not that: every answer carries one.
    data["is_order"] = _flag(data.get("is_order"))
    if data["is_order"] is False and reject is None:
        return None
    # Any other reason, one the code does not know included, turns the post
    # away (pipeline.stage_2_outcome): an answer is never let through for the
    # spelling of its reason. The journal keeps the reason as it was written.
    data["reject"] = None if named_vacancy else reject
    # A section that cannot be read is an order: an order's card has to quote
    # its task where a vacancy's does not.
    data["section"] = "vacancy" if named_vacancy else _section(data.get("section"))
    # Lists of strings from here on, whatever came back: a stack sent as a dict
    # of areas once made the card raise on every retry, for the order's week.
    for key in ("stack", "red_flags"):
        raw = data.get(key)
        data[key] = [str(x) for x in raw] if isinstance(raw, list) else [str(raw)] if raw else []
    # The English of the card's words, texts only: what a model writes in
    # place of one — an object, a list, true — would be drawn as its repr,
    # and the card has the Russian to fall back on.
    for key in WRITTEN:
        raw = data.get(key + ENGLISH)
        data[key + ENGLISH] = [t for t in map(_text, raw if isinstance(raw, list) else [raw]) if t] \
            if key == "red_flags" else _text(raw)
    # Checked against the messages as the model was shown them, so a quote it
    # "found" outside the truncated window counts as not found — and without
    # the POSTED IN line, which is the same words on every post from a board.
    data["tier"] = tier(data, message, title_only)
    # Ours to write, never the model's: "hidden" would mark the card as one
    # nobody was sent (store._FOLDABLE).
    data.pop("hidden", None)
    # The facts users are matched on, each one checked, and the dollar amount
    # worked out here rather than taken from the model (core/facts.py).
    data.update(facts.read(data))
    return data


def prompts() -> dict[str, str]:
    """Every system prompt as this process would send it now, by name."""
    return {"classify": CLASSIFY_PROMPT, "parse": PARSE_PROMPT}
