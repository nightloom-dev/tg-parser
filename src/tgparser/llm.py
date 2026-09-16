"""LLM pipeline over any OpenAI-compatible endpoint.

Stage 1 classifies a *batch* of bare messages (cheap model, no context) — one
request per ~20 messages instead of one per message. Stage 2 re-reads only the
survivors with their preceding messages, applies the strict criteria, and
extracts fields. Whatever fails those criteria is tiered down, never dropped.

A third call, `draft_reply`, runs only for orders that survived all of that and
turned out to be new: the first message to send the client, written against a
fixed template with every slot filled from this particular order.
"""

import asyncio
import html
import json
import logging
import os
import re

from openai import AsyncOpenAI

from . import bot
from .config import cfg

log = logging.getLogger(__name__)

_client = None


def client() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(base_url=cfg.llm_base_url, api_key=cfg.llm_api_key)
    return _client


CLASSIFY_PROMPT = """\
You screen messages from freelance chats. Decide which ones are a CLIENT LOOKING \
TO HIRE for IT work (development, design, devops, QA, data).

Only software development counts: backend, frontend, mobile, devops, QA, data, \
Telegram bots, game dev, embedded, and other engineering roles. UI/UX and product \
design count only when bundled with frontend work. Everything outside IT is no, \
however well paid: SMM, targeting and ads, SEO, copywriting, presentation or \
graphic design, marketplace and Avito managers, support, moderation, sales, \
mass-mailing, account farming, cold calls, manual data entry.

Say yes for: freelance orders/project work, "ищу разработчика", project \
briefs, RFPs, and fragments that look like the start or continuation of one.
Say no, even when unsure, for: freelancers or studios advertising themselves, \
portfolio and price-list posts, job-seeker CVs, course and channel ads, digests \
of several openings, chatter, memes, and any non-IT role above. Also no for \
posts that promise money with no stated task ("лёгкий заработок", "подробности \
в личке"). Full-time/office/in-house vacancies are ALWAYS no, even for a dev \
role — only orders or project-based engagements qualify.

Within IT orders, recall matters more than precision: when a message might be a \
development order, say yes. That leniency never extends to the categories above.

Return JSON only: {"ids": [<id of every message that qualifies>]}"""

PARSE_PROMPT = """\
Extract the client's order from the CANDIDATE message. The PRECEDING messages are \
context from the same chat and may hold parts of the same order.

Stage 1 was deliberately loose, so most of what reaches you is not an order. You \
are the strict gate: apply the criteria below literally, never stretch them to fit.

QUALIFIES: a client with a concrete software task, looking to pay someone to build \
it — freelance orders, project work, briefs, RFPs. Software development only: \
backend, frontend, mobile, devops, QA, data, Telegram bots, game dev, embedded. \
UI/UX and product design count only when bundled with the frontend work they belong to.

DOES NOT QUALIFY — pick the FIRST reason that applies and put it in "reject":
  "not_dev"    — the work is not software development: SMM, targeting and ads, \
copywriting, SEO, WhatsApp or Telegram mass-mailing, cold calls, account farming, \
standalone graphic or presentation design, marketplace/Avito management, manual \
data entry, moderation, support, sales.
  "vacancy"    — full-time, in-house or office employment: monthly salary, \
probation month, staff position, fixed schedule. Applies even to developer roles.
  "ad"         — advertising: a course or channel promo, a service offer, \
a roundup of other channels, an affiliate or referral post.
  "self_promo" — a freelancer or studio advertising themselves, or a CV.
  "digest"     — several unrelated openings or offers bundled into one post. It is \
not a single order, so it cannot be parsed as one, even if one entry looks like dev work.
  "no_task"    — money, urgency or secrecy but no stated deliverable: "лёгкий \
заработок", "временная работа, высокая оплата", "подробности в личке". Classic bait.
Set "reject" to null only when none of them applies.

"dev_evidence" must be a fragment copied VERBATIM out of the CANDIDATE or the \
PRECEDING messages that names the concrete thing to build, or the technology to \
build it with. Never paraphrase, never invent, never quote a bare role name on its \
own. If no such fragment exists in the text, return null — that by itself means \
this is not an order worth sending.

Return JSON only, with exactly these keys:
{
  "is_order":     true | false,
  "reject":       null | "not_dev" | "vacancy" | "ad" | "self_promo" | "digest" | "no_task",
  "dev_evidence": "verbatim fragment, or null",
  "role":         "short role title, e.g. Backend-разработчик",
  "stack":        ["technology", ...],
  "budget":       "verbatim as stated, or null",
  "description":  "2-4 sentence summary of the task",
  "red_flags":    ["concerns: no budget, unrealistic deadline, unpaid test task, vague scope"],
  "client":       "@username or null"
}
Set is_order false only when the message is nobody trying to get work done at all: \
chatter, memes, news, questions, a job seeker's CV. Anything that IS an offer of \
work but fails the criteria keeps is_order true and carries a "reject" instead.
Write role/description in the language of the original message."""

# The shape every draft keeps. Written by the operators, so the model rewrites
# the words but never the beats: what the task is, why us, what we need to know,
# what happens next. Slots in [brackets] are the parts that must change.
REPLY_TEMPLATE = """\
Привет! Пишу по задаче на [что нужно сделать].

Мы команда профильных Web3/Web2 инженеров. Эта задача отлично ложится в наш \
профиль - мы как раз специализируемся на [2-4 направления под этот заказ], \
подобные проекты уже реализовывали.

Чтобы не пушить вас на долгий колл без подготовки, скинь, пожалуйста, базовые вводные:

1. [вопрос]
2. [вопрос]

Я посмотрю и сориентирую, сможем ли мы это закрыть, и дам предварительную \
оценку по стоимости и таймлайну."""

REPLY_PROMPT = f"""\
You write the first message an outsourcing team sends a client who just posted \
the order below. Follow this template — its four beats, its tone, its length:

{REPLY_TEMPLATE}

Fill every slot from THIS order, and adapt the wording around them as much as \
the order needs — the template is a shape, not a script:
* "по задаче на [...]" — name the actual thing to build in 2-6 words, in the \
client's own terms ("бота для приёма платежей в TON", "маркетплейс на Next.js").
* "[2-4 направления под этот заказ]" — the areas that match this order and \
nothing else: сайты, боты, смарт-контракты, инфраструктура, интеграции, \
мобильные приложения, дата-пайплайны. Never claim a technology this order does \
not call for, and never claim a named past client.
* 2-3 numbered questions, and only ones this order actually leaves open: scope \
that is missing, integrations, who provides design or infrastructure, what \
already exists, deadline, budget range, access and rights. Never ask something \
the message already answers — that is the tell of a mass-sent reply.
* Drop or rewrite any sentence that reads wrong for this order (a client who \
already gave a budget and a deadline does not need to be asked for them).

Hard rules: no prices, no promised deadlines, no invented track record, no \
links, no emoji, no markdown. Plain text, under {{max_chars}} characters. \
Address the client the way the template does. Write in the language of the \
client's message — if the order is in English, the whole reply is in English.

Return JSON only: {{{{"reply": "<the message, newlines included>"}}}}"""

REJECT_REASONS = ("not_dev", "vacancy", "ad", "self_promo", "digest", "no_task")

# Reasons that mean "not IT work for hire at all": dropped outright, never
# delivered. `vacancy` stays deliverable — an in-house dev role is still IT, and
# the operator decides. Override with DROP_REASONS in the environment.
DROP_REASONS = frozenset(
    x for x in os.environ.get(
        "DROP_REASONS", "not_dev ad self_promo digest no_task"
    ).replace(",", " ").split() if x in REJECT_REASONS
)

_WS = re.compile(r"\s+")


def _flat(text: str) -> str:
    return _WS.sub(" ", text).strip().lower()


def tier(data: dict, haystack: str) -> str:
    """'a' for the clean feed, 'b' for everything doubtful.

    Nothing is dropped here — stage 1 already runs recall-first, and a rejected
    message still goes to the operator's private chat. The verbatim quote is the
    part a model cannot fake: a WhatsApp-blast ad or an "easy money" post has no
    buildable deliverable to cite, so it lands in b no matter how confident the
    wording was.
    """
    if data.get("reject") in REJECT_REASONS:
        return "b"
    quote = _flat(str(data.get("dev_evidence") or ""))
    return "a" if len(quote) >= 8 and quote in _flat(haystack) else "b"


_fails = 0
_alerted_at: float | None = None


async def _health(exc: BaseException | None) -> None:
    """Watch the provider through the only signal we have: consecutive failures.

    One failure is a bad response; a run of them is the account, the key or the
    endpoint. Nothing else notices — every call site already falls back quietly —
    so an expired subscription would otherwise only show up in the log.
    """
    global _fails, _alerted_at
    now = asyncio.get_running_loop().time()
    if exc is None:
        _fails = 0
        if _alerted_at is not None:
            _alerted_at = None
            await bot.alert("✅ LLM снова отвечает.")
        return
    _fails += 1
    if _fails < cfg.llm_alert_after:
        return
    if _alerted_at is not None and now - _alerted_at < cfg.llm_alert_every:
        return
    _alerted_at = now
    await bot.alert(
        f"🚨 <b>LLM не отвечает</b>\n{_fails} ошибок подряд, разбор сообщений стоит.\n\n"
        f"<code>{html.escape(f'{type(exc).__name__}: {exc}')[:600]}</code>\n\n"
        f"Проверь ключ, подписку и {html.escape(cfg.llm_base_url)}"
    )


async def _json_call(model: str, system: str, user: str) -> dict:
    try:
        resp = await client().chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            temperature=0,
        )
        data = json.loads(resp.choices[0].message.content or "{}")
    except Exception as exc:
        await _health(exc)
        raise
    await _health(None)
    return data


async def classify(texts: list[str]) -> list[bool]:
    """Stage 1. Returns a mask the same length as `texts`."""
    if not texts:
        return []
    numbered = "\n\n".join(f"### {i}\n{t[:1500]}" for i, t in enumerate(texts))
    try:
        data = await _json_call(cfg.model_cheap, CLASSIFY_PROMPT, numbered)
        hits = {int(i) for i in data.get("ids", [])}
    except Exception:
        # Recall over precision: a broken classifier must not silently swallow
        # orders, so an unclassifiable batch goes through to stage 2 whole.
        log.exception("stage-1 failed, passing batch through")
        return [True] * len(texts)
    return [i in hits for i in range(len(texts))]


async def parse(context: list[str], candidate: str) -> dict | None:
    """Stage 2. The strict gate: same criteria stage 1 lists, applied for real,
    plus a tier. None only when the message is not an offer of work at all."""
    ctx = "\n---\n".join(context[-cfg.context_size:]) or "(none)"
    user = f"PRECEDING MESSAGES:\n{ctx}\n\n=====\n\nCANDIDATE:\n{candidate[:4000]}"
    try:
        data = await _json_call(cfg.model_smart, PARSE_PROMPT, user)
    except Exception:
        log.exception("stage-2 failed")
        return None
    if not data.get("is_order"):
        return None
    if data.get("reject") not in REJECT_REASONS:
        data["reject"] = None
    # Checked against the same string the model was shown, so a quote it "found"
    # outside the truncated window counts as not found.
    data["tier"] = tier(data, user)
    return data


async def draft_reply(payload: dict, text: str) -> str | None:
    """A ready-to-send first message to the client, or None.

    Called once per *new* order, after dedup — a repost costs nothing here. The
    model is given both the parsed fields and the original message: the fields
    say what the task is, the raw text is where the client's own wording and the
    holes worth asking about actually live.
    """
    if not cfg.reply_tiers:
        return None
    order = {k: payload.get(k) for k in ("role", "stack", "budget", "description", "red_flags")}
    user = (
        f"ORDER (parsed):\n{json.dumps(order, ensure_ascii=False, indent=1)}\n\n"
        f"ORIGINAL MESSAGE:\n{text[:2000]}"
    )
    prompt = REPLY_PROMPT.format(max_chars=cfg.reply_max_chars)
    try:
        data = await asyncio.wait_for(
            _json_call(cfg.model_reply, prompt, user), cfg.reply_timeout
        )
    except TimeoutError:
        # Delivery waits on this call, so a hung provider must not hold the card.
        log.warning("reply draft timed out after %ss", cfg.reply_timeout)
        return None
    except Exception:
        log.exception("reply draft failed")
        return None
    draft = str(data.get("reply") or "").strip()
    return draft[:cfg.reply_max_chars] or None
