"""LLM pipeline over any OpenAI-compatible endpoint.

Stage 1 classifies a *batch* of bare messages (cheap model, no context) — one
request per ~20 messages instead of one per message. Stage 2 re-reads only the
survivors with their preceding messages, applies the strict criteria, and
extracts fields. Whatever fails those criteria is tiered down, never dropped.

Two more calls run only for orders that survived all of that and turned out to
be new, side by side. `score_order` is stage 3: how well the order fits this
team, 1 to 5, read against the profile in `core.profile`. `draft_reply` is the
first message to send the client. There is no template behind it — the model
sizes and shapes the reply to the order itself, so a five-page landing gets a
couple of sentences and a year of app development gets a real proposal.
"""

import asyncio
import contextlib
import email.utils
import html
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from datetime import datetime

import openai
from openai import AsyncOpenAI

from . import config, notify, profile, store
from .config import cfg

log = logging.getLogger(__name__)

_client = None


def client() -> AsyncOpenAI:
    global _client
    if _client is None:
        # No retries of the SDK's own: _request is the one retry policy, and
        # the SDK's would triple every probe and every timeout under it.
        _client = AsyncOpenAI(
            base_url=cfg.llm_base_url, api_key=cfg.llm_api_key,
            timeout=cfg.llm_timeout, max_retries=0,
        )
    return _client


CLASSIFY_PROMPT = """\
You screen messages from freelance chats and job boards. Decide which ones are a \
CLIENT LOOKING TO HIRE for IT work (development, design, devops, QA, data).

Only software development counts: backend, frontend, mobile, devops, QA, data, \
Telegram bots, game dev, embedded, workflow automation and integrations (n8n, \
Make, Zapier, API and webhook glue), and other engineering roles. Building an \
automation counts even when what it automates does not: an n8n workflow for a \
sales team is development, doing the sales is not. UI/UX and product design \
count only when bundled with frontend work. Everything outside IT is no, \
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
context from the same chat and may hold parts of the same order. POSTED IN, when \
present, names the board or thread the message was posted in: it is the setting, \
not part of the message, and never a source for "dev_evidence".

Stage 1 was deliberately loose, so most of what reaches you is not an order. You \
are the strict gate: apply the criteria below literally, never stretch them to fit.

QUALIFIES: a client with a concrete software task, looking to pay someone to build \
it — freelance orders, project work, briefs, RFPs. Software development only: \
backend, frontend, mobile, devops, QA, data, Telegram bots, game dev, embedded, \
workflow automation and integrations (n8n, Make, Zapier, API and webhook glue). \
UI/UX and product design count only when bundled with the frontend work they belong to.

DOES NOT QUALIFY — pick the FIRST reason that applies and put it in "reject":
  "not_dev"    — the work is not software development: SMM, targeting and ads, \
copywriting, SEO, WhatsApp or Telegram mass-mailing, cold calls, account farming, \
standalone graphic or presentation design, marketplace/Avito management, manual \
data entry, moderation, support, sales. Building an automation or an integration \
FOR any of these is development and does not take this reason.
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

# What a draft may claim about "us", and how it talks. Operators own this
# block: every fact about the team in a draft comes from here and nowhere else,
# so a change of positioning is a change here, not in the prompt below.
REPLY_ABOUT_US = """\
Мы — команда профильных Web3/Web2 инженеров. Направления: сайты и веб-приложения, \
Telegram-боты, смарт-контракты, инфраструктура и devops, интеграции, мобильные \
приложения, дата-пайплайны. Подобные проекты уже реализовывали.
Тон: живой и по делу, на «вы», без канцелярита и без продажного напора. \
Начинаем с «Привет!» и с задачи клиента, названной его же словами."""

# Deliberately not a template. A template fixes the shape — "two or three
# questions", "one paragraph on us" — and the shape is exactly what has to
# change between a landing page and a long-term product. The prompt describes
# the range and makes the model pick a point on it before it writes.
REPLY_PROMPT = """\
You write the first message an outsourcing team sends a client who just posted \
the order below. There is no template. The message takes its shape from the \
order: what it is, how big it is, how much the client has already said, and \
what they asked for. The client should feel it was written for this post by \
someone who read it — not pasted.

WHO IS WRITING — the only facts you may state about the team:
{about}

SIZE THE REPLY TO THE ORDER. Judge the scope from the message and the parsed \
fields, then let the length, the depth and the number of questions follow it:
* A small, well-specified task — a landing, a bug fix, a one-off script, a \
simple bot, a few pages of layout: two to four short sentences. At most one \
question, and only if an estimate is impossible without it. Mostly: we do \
this, and here is the next step.
* A medium project — a bot with integrations, a shop with a backend, an MVP \
with a clear brief: a short paragraph on the task and why it fits us, then one \
to three pointed questions, then the next step.
* A large or long-term engagement — an app from scratch, ongoing development, \
a team extension, a platform: show in a few concrete words that you understood \
the scope, name the areas of ours it touches, say in a sentence or two how we \
would approach it (discovery, MVP first, phases, support after release), ask \
the three to five questions that actually shape an estimate (what already \
exists, design, stack preferences, integrations, timeline, working format), \
and offer a short call.
These are anchors, not boxes. A big order with an exhaustive brief needs fewer \
questions than a two-line "нужно приложение"; a tiny task with an odd \
constraint may deserve one.

ANSWER WHAT THE CLIENT ASKED FOR. A post that asks for a portfolio, a rate, \
experience, a CV, a filled form or a message to a specific place gets that \
addressed (offer relevant cases in DM, say you will send what they asked for) \
rather than ignored. A stated condition — "только ИП/ООО", "нужен договор", \
"оплата по этапам" — gets a brief acknowledgement.

QUESTIONS. Only what the message actually leaves open and what changes the \
estimate: missing scope, integrations, who provides design or infrastructure, \
what already exists, deadline, budget range, access and rights. Never ask what \
the post already answers — that is the tell of a mass-sent reply. Numbered when \
there are several, inline when there is one.

NEXT STEP. End with what happens next, sized the same way: an estimate of cost \
and timeline once they answer, a short call for a large project, or an estimate \
right away for a task that needs no answers. No pressure, no deadline on them.

Hard rules: no prices, no promised deadlines, no invented track record, no named \
past clients, never claim a technology or an area this order does not call for, \
no links, no emoji, no markdown. Plain text. Under {max_chars} characters at the \
very most — that ceiling is for the largest orders; a small task should land well \
under half of it. Write in the language of the client's message — if the order \
is in English, the whole reply is in English.

Return JSON only:
{{"size": "small" | "medium" | "large", "reply": "<the message, newlines included>"}}
"size" is your read of the order. Decide it first, then write to it."""

# The model's own read of the order, returned next to the draft. Logged, not
# stored: it is there so a replay run shows whether small orders are actually
# getting short replies, not for anything downstream.
REPLY_SIZES = ("small", "medium", "large")

# Stage 3. Stages 1 and 2 decide whether a post is an IT order at all; neither
# knows who we are. This one does, and nothing else: the scale is anchored to
# conditions the model can check, because without them nearly everything comes
# back a 4, and what the team takes or refuses lives in the profile, not here.
SCORE_PROMPT = """\
You are the last check before an order reaches the people who answer it. The \
stages before you already decided this is a real IT order; do not judge that \
again. Your question is a different one: how well does it fit THIS team, and is \
it still worth answering. Answer on a scale of 1 to 5.

TEAM — who we are, what we build and with what:
{team}

PORTFOLIO — projects we have done, one per "##" heading:
{portfolio}

THE SCALE. Pick the highest level whose every condition holds:
5 — our core: the direction and the stack are ones TEAM lists, a PORTFOLIO case \
is close to it (waived while the portfolio is empty), the scope is clear enough \
to estimate, the budget, if stated, is not below any minimum TEAM names, and \
nothing suggests the order is closed.
4 — ours: the direction and the stack match TEAM, but there is no close case, or \
one open question: no budget, a vague scope.
3 — doable: we could build it, but it is off our core — part of the stack is not \
in TEAM, or the direction is one TEAM does not list — or it is ours with a real \
risk: a low budget, an unrealistic deadline, an unpaid test task.
2 — unlikely: mostly a stack or a direction TEAM does not list, a way of working \
TEAM says it does not take, a budget clearly under its minimum, or a stale order.
1 — no: something TEAM says it does not take at all, or an order that is clearly \
closed or expired.

FRESHNESS. TODAY and POSTED are given. The order is stale when a deadline in it \
has already passed, when it says the work is taken ("нашли", "закрыто", \
"неактуально", "found someone", "closed"), or when an urgent task ("срочно", \
"сегодня", "ASAP") was posted days ago. A stale order scores 2 at most.

Judge only by the order, TEAM and PORTFOLIO. Never assume a technology TEAM does \
not list, never assume the client will pay more than stated. A STAGE 2 FLAG, when \
there is one, is what already made the order doubtful: weigh it against what TEAM \
says about it.

TEAM may list what it takes in order of priority. When an order sits between two \
levels, the rank of its direction decides: near the top of that list it takes the \
higher level, near the bottom the lower one. The rank never moves an order further.

Return JSON only, keys in this order — the reasons first, the number last:
{{
  "fit":     ["what matches: direction, stack, domain; a few words each"],
  "gaps":    ["what does not match, or a risk; a few words each"],
  "cases":   ["the exact '##' title of each close PORTFOLIO case, at most 2"],
  "stale":   true | false,
  "summary": "one sentence in Russian for the person reading the card: why this score",
  "score":   1 | 2 | 3 | 4 | 5
}}"""

SCORE_LEVELS = range(1, 6)
# Whatever the model put in "score", a stale order is never read as worth answering.
STALE_CAP = 2
SCORE_SUMMARY_CHARS = 300

REJECT_REASONS = ("not_dev", "vacancy", "ad", "self_promo", "digest", "no_task")

# What made stage 2 doubt an order, in the words stage 3 is shown. Every reason
# is here, not only `vacancy`: which of them get delivered is DROP_REASONS.
STAGE2_FLAGS = {
    "not_dev": "the work may not be software development",
    "vacancy": "full-time, in-house or office employment rather than an order",
    "ad": "may be advertising rather than an order",
    "self_promo": "may be a freelancer or a studio advertising themselves",
    "digest": "several unrelated openings in one post",
    "no_task": "money or urgency, but no stated deliverable",
    None: "no fragment of the text names the concrete thing to build",
}

# Reasons that mean "not IT work for hire at all": dropped outright, never
# delivered. `vacancy` stays deliverable — an in-house dev role is still IT, and
# the operator decides. Override with DROP_REASONS in the environment; the
# filtering happens here because this is where the reasons themselves are
# defined, so a typo in the variable is ignored rather than silently disabling
# a gate.
DROP_REASONS = frozenset(x for x in cfg.drop_reasons if x in REJECT_REASONS)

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


async def _health(exc: BaseException | None, gate: "_Gate") -> None:
    """Watch a model through the only signal we have: consecutive failures.

    One failure is a bad response; a run of them is the account, the key or the
    endpoint. Nothing else notices — every call waits or falls back quietly —
    so an expired subscription would otherwise only show up in the log. Per
    model, like the pause: one model's limit is not another's outage, and a
    model that works must not keep announcing that one which does not is back.
    """
    now = asyncio.get_running_loop().time()
    if exc is None:
        if gate.fails:
            # Only on the way back up: this runs after every successful call.
            log.info("%s answering again after %d failure(s) in a row", gate.model, gate.fails)
        gate.fails = 0
        if gate.alerted_at is not None:
            gate.alerted_at = None
            await notify.alert(
                f"✅ LLM снова отвечает · {html.escape(gate.model)}. "
                f"Разбираю очередь: {store.pending_count()}."
            )
        return
    gate.fails += 1
    if gate.fails < cfg.llm_alert_after:
        return
    if gate.alerted_at is not None and now - gate.alerted_at < cfg.llm_alert_every:
        return
    gate.alerted_at = now
    await notify.alert(
        f"🚨 <b>LLM не отвечает</b> · {html.escape(gate.model)}\n"
        f"{gate.fails} ошибок подряд. {_what_waits(gate)}\n\n"
        f"<code>{html.escape(f'{type(exc).__name__}: {exc}')[:600]}</code>\n\n"
        f"Проверь ключ, подписку и {html.escape(cfg.llm_base_url)}"
    )


def _what_waits(gate: "_Gate") -> str:
    """What the admins are told happens meanwhile — which depends on what the
    model is for: the posts wait for the two stages, the cards do not wait for
    the score or the draft."""
    if gate.model in (cfg.model_cheap, cfg.model_smart):
        text = (
            f"Разбор ждёт, сообщения не теряются: в очереди {store.pending_count()}. "
            "Продолжу сам, как только LLM ответит."
        )
    else:
        text = "Карточки уходят без оценки и черновика, пока модель не ответит."
    if gate.resume_at is not None:
        at = datetime.fromtimestamp(gate.resume_at, config.tz())
        when = f"{at:%H:%M}" if at.date() == datetime.now(config.tz()).date() else f"{at:%d.%m %H:%M}"
        text += f"\nЛимит провайдера сбросится в {when} ({html.escape(cfg.recap_tz)})."
    return text


# --- when the provider is down -----------------------------------------------

# About the account, never about one request: the key (401), credits (402), a
# rate limit (429). A call that gets one waits for as long as it takes.
_ACCOUNT = frozenset({401, 402, 429})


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
    return exc.status_code in _ACCOUNT or (exc.status_code == 403 and not _moderated(exc))


def _outage(exc: BaseException) -> bool:
    """The provider is not answering, as far as one response can tell: the
    certain kind above, or the kind that usually is and can be one request's
    doing — the model or route not there (404), a timeout, a 5xx, a dropped
    connection. Everything else refuses this request alone."""
    if _certain(exc) or isinstance(exc, openai.APIConnectionError):  # timeouts included
        return True
    return isinstance(exc, openai.APIStatusError) and (
        exc.status_code in (404, 408) or exc.status_code >= 500
    )


class _Gate:
    """One model's standing with the provider.

    Per model, because limits are: a free model's daily cap says nothing about
    the paid one the score runs on, and one model's outage must not pause the
    others. `answered` counts usable answers, ever — the evidence that a
    request which keeps failing is failing on its own (see pipeline._setback).
    """

    def __init__(self, model: str) -> None:
        self.model = model
        # While it is down: when the next call may go out, on the monotonic
        # clock, and the wall-clock moment the provider named for its reset,
        # if it named one — that one is only ever shown to people.
        self.down_until: float | None = None
        self.resume_at: float | None = None
        self.backoff = 0.0
        # Held by the one call that goes out to see whether the model is back.
        # Everybody else waits behind it rather than fails alongside it.
        self.probe = asyncio.Lock()
        self.answered = 0
        # Consecutive failures, and when the admins last heard about them.
        self.fails = 0
        self.alerted_at: float | None = None

    def up(self) -> None:
        self.down_until = self.resume_at = None
        self.backoff = 0.0


_gates: dict[str, _Gate] = {}


def _gate(model: str) -> _Gate:
    if (gate := _gates.get(model)) is None:
        gate = _gates[model] = _Gate(model)
    return gate


def answered(model: str) -> int:
    """Usable answers `model` has given since the start. The pipeline compares
    two readings to tell a post that fails alone from a model that is down."""
    return _gate(model).answered


def state() -> list[tuple[str, int, bool]]:
    """(model, failures in a row, paused) for every model in trouble, for /status."""
    return sorted(
        (model, gate.fails, gate.down_until is not None)
        for model, gate in _gates.items() if gate.fails or gate.down_until is not None
    )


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


async def _request(**kw):
    """client().chat.completions.create, through the model's gate.

    An account-wide outage — a rate limit, no credits, a dead key — is waited
    out here, however long: nothing above has to tell "the model said no" from
    "the model was not there". While a model is down one call at a time goes
    out to it, at the pace _hold sets, and the rest queue behind it.

    An outage that could be this request's doing ends sooner. If the model
    answered other calls since this one started, it is this request: the
    error is raised as it is, and the model is not paused over it. If nobody
    was answered, the call waits like for any outage, and after _STALL_AFTER
    such failures raises Stalled. Anything else is raised as it was.
    """
    gate = _gate(kw["model"])
    started, streak = gate.answered, 0
    while True:
        probe = gate.down_until is not None
        if probe:
            await gate.probe.acquire()
            if gate.down_until is None:
                # The probe ahead of this one found the model back.
                gate.probe.release()
                continue
        try:
            if probe:
                await asyncio.sleep(max(0.0, gate.down_until - time.monotonic()))
            resp = await client().chat.completions.create(**kw)
        except Exception as exc:
            if not _outage(exc) or (not _certain(exc) and gate.answered > started):
                if probe and isinstance(exc, openai.APIStatusError):
                    # The probe was answered, if only with a refusal. Not any
                    # call's refusal: one that went out before the pause says
                    # nothing about now.
                    gate.up()
                raise
            # Before the lock is let go below, so the next in line already
            # sleeps to the new time.
            failure, wait = exc, _hold(gate, exc, probe)
        else:
            gate.up()
            return resp
        finally:
            if probe:
                gate.probe.release()
        log.warning(
            "%s unavailable, next try in %.0fs: %s: %.300s",
            gate.model, wait, type(failure).__name__, failure,
        )
        await _health(failure, gate)
        if not _certain(failure):
            streak += 1
            if streak >= _STALL_AFTER:
                raise Stalled(f"{type(failure).__name__}: {failure}") from failure


# A model that answers in prose, or wraps the object in ```json, is still
# answering — the object is in there and only needs digging out.
_FENCE = re.compile(r"```(?:json)?\s*(.+?)\s*```", re.S)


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
    """The text of the first choice.

    No choices, or nothing in them — a reasoning model out of tokens, a content
    filter, a route that answered 200 with an error inside — is no answer, and
    is retried like one. It used to read as "{}": no ids, so a whole batch of
    "no" from stage 1, and "not an order" from stage 2.
    """
    choices = getattr(resp, "choices", None) or []
    message = getattr(choices[0], "message", None) if choices else None
    content = getattr(message, "content", None)
    if not isinstance(content, str) or not content.strip():
        raise json.JSONDecodeError("empty answer", str(content or ""), 0)
    return content


# `response_format` is a request, not a guarantee: a router alias like
# `openrouter/free` picks a different model per call, and some of what it picks
# are not general-purpose chat models at all — a content-safety classifier
# answers "User Safety: safe" to any prompt on earth. Retrying is what fixes
# that, because the next call lands on a different model; the attempt is cheap
# next to the batch of messages that otherwise skips the stage entirely.
_JSON_ATTEMPTS = cfg.llm_json_attempts


async def _json_call(
    model: str, system: str, user: str, *, check: Callable[[dict], bool] | None = None,
) -> dict:
    """One JSON object from `model`, shaped the way `check` wants it.

    A request that gets no usable answer — no JSON, a refusal, an outage that
    turned out to be its own — is tried _JSON_ATTEMPTS times and then raised.
    Stalled is raised at once: the model looks down, and the post is better
    off set aside than held here (see pipeline._setback).
    """
    gate = _gate(model)
    last: Exception | None = None
    for attempt in range(_JSON_ATTEMPTS):
        # Named before the call: httpx raises JSONDecodeError of its own when a
        # provider answers with a non-JSON body, and that lands in the handler
        # below with neither of these assigned.
        raw, served_by = "", model
        try:
            resp = await _request(
                model=model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                response_format={"type": "json_object"},
                temperature=0,
            )
            served_by = getattr(resp, "model", None) or model
            raw = _content(resp)
            data = _loads(raw)
            if check is not None and not check(data):
                raise json.JSONDecodeError("not the object asked for", raw, 0)
        except Stalled:
            # _request has reported each failure behind it to _health already.
            raise
        except json.JSONDecodeError as exc:
            # The model answered something; naming it and quoting the answer is
            # the only way to tell a bad prompt from a bad model in the log.
            last = exc
            log.warning(
                "%s (attempt %d/%d) returned no JSON: %s: %.200r",
                served_by, attempt + 1, _JSON_ATTEMPTS, exc.msg, raw,
            )
            continue
        except openai.APIError as exc:
            # This one request refused, or failed while the model answered
            # others. Same reasoning as a non-JSON answer: behind a router
            # alias the next call is another model.
            last = exc
            log.warning(
                "%s (attempt %d/%d) refused: %s: %.200s",
                model, attempt + 1, _JSON_ATTEMPTS, type(exc).__name__, exc,
            )
            continue
        except Exception as exc:
            await _health(exc, gate)
            raise
        gate.answered += 1
        await _health(None, gate)
        return data
    await _health(last, gate)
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
            cfg.model_cheap, CLASSIFY_PROMPT, numbered, check=lambda d: _ids(d) is not None
        )
    except Stalled:
        raise
    except Exception:
        # Recall over precision: a broken classifier must not silently swallow
        # orders, so an unclassifiable batch goes through to stage 2 whole. A
        # model that is down never gets here — or every batch of the outage
        # would be billed to stage 2 one post at a time.
        log.exception("stage-1 failed, passing batch through")
        return [True] * len(texts)
    hits = _ids(data) or set()
    return [i in hits for i in range(len(texts))]


def _verdict(data: dict) -> bool:
    return data.get("is_order") in (True, False, "true", "false")


async def parse(context: Sequence[str], candidate: str, about: str = "") -> dict | None:
    """Stage 2. The strict gate: same criteria stage 1 lists, applied for real,
    plus a tier. None only when the message is not an offer of work at all.

    Raises when there is no verdict to be had. The caller must not read that
    as "not an order" — that is how a night of rate limits once went into
    "мимо" as a column of non-orders: the post is set aside and tried again.
    """
    # A slice from -0 is the whole tuple, so CONTEXT_SIZE=0 has to be spelled
    # out: it means none, not all.
    shown = context[-cfg.context_size:] if cfg.context_size > 0 else ()
    ctx = "\n---\n".join(shown) or "(none)"
    message = f"PRECEDING MESSAGES:\n{ctx}\n\n=====\n\nCANDIDATE:\n{candidate[:4000]}"
    user = f"POSTED IN: {about}\n\n{message}" if about else message
    data = await _json_call(cfg.model_smart, PARSE_PROMPT, user, check=_verdict)
    if data.get("is_order") in (False, "false"):
        return None
    if data.get("reject") not in REJECT_REASONS:
        data["reject"] = None
    # Checked against the messages as the model was shown them, so a quote it
    # "found" outside the truncated window counts as not found — and without
    # the POSTED IN line, which is the same words on every post from a board.
    data["tier"] = tier(data, message)
    return data


async def draft_reply(payload: dict, text: str) -> str | None:
    """A ready-to-send first message to the client, or None.

    Called once per *new* order, after dedup — a repost costs nothing here. The
    model is given both the parsed fields and the original message: the fields
    say what the task is, the raw text is where the client's own wording, the
    real size of the job and the holes worth asking about actually live. The
    shape of the reply is the model's call as well — see REPLY_PROMPT.
    """
    if not cfg.reply_tiers:
        return None
    order = {k: payload.get(k) for k in ("role", "stack", "budget", "description", "red_flags")}
    # Same window stage 2 reads. A long brief is exactly the order whose reply
    # has to be sized up, and it cannot be sized to what was cut off.
    user = (
        f"ORDER (parsed):\n{json.dumps(order, ensure_ascii=False, indent=1)}\n\n"
        f"ORIGINAL MESSAGE:\n{text[:4000]}"
    )
    prompt = REPLY_PROMPT.format(about=REPLY_ABOUT_US, max_chars=cfg.reply_max_chars)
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
    if not draft:
        return None
    size = data.get("size") if data.get("size") in REPLY_SIZES else "?"
    log.info("reply draft: size=%s, %d chars", size, len(draft))
    return draft[:cfg.reply_max_chars]


def _posted(at: int, now: datetime) -> str:
    """POSTED as the model is shown it: the moment, and how long before TODAY."""
    if not at:
        return "unknown"
    posted = datetime.fromtimestamp(at, now.tzinfo)
    # From the timestamps, not `now - posted`: two datetimes sharing a tzinfo
    # are subtracted as wall-clock times, an hour off across a DST change.
    hours = max(0.0, (now.timestamp() - at) / 3600)
    ago = f"{hours:.0f} h ago" if hours < 48 else f"{hours / 24:.0f} days ago"
    return f"{posted:%Y-%m-%d %H:%M} ({ago})"


def _level(raw: object) -> int | None:
    """The score as one of 1..5, or None. A whole float and a number sent as a
    string still count; True does not, though Python would call it 1."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit():
        raw = int(raw.strip())
    return raw if isinstance(raw, int) and raw in SCORE_LEVELS else None


def _cited(raw: object) -> list[str]:
    """Portfolio cases the model named that portfolio.md actually has, spelled
    the way portfolio.md spells them. At most two."""
    known = {case.casefold(): case for case in profile.cases()}
    found: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        name = str(item).strip().lstrip("#").strip().strip("\"'«»").strip()
        case = known.get(name.casefold())
        if case and case not in found:
            found.append(case)
    return found[:2]


async def score_order(payload: dict, text: str, posted_at: int = 0) -> dict | None:
    """Stage 3: how well a new order fits the team, as
    {"n": 1..5, "summary": str, "cases": [str], "stale": bool}. None when it
    could not be scored — and then the card goes out as it always did.

    Called once per *new* order, next to draft_reply and with the same contract:
    never raises, whatever breaks — the provider, the answer, the profile on
    disk — and a provider that hangs loses the score, not the order.
    """
    try:
        return await asyncio.wait_for(_score(payload, text, posted_at), cfg.score_timeout)
    except TimeoutError:
        log.warning("score timed out after %ss", cfg.score_timeout)
    except Exception:
        log.exception("score failed")
    return None


async def _score(payload: dict, text: str, posted_at: int) -> dict | None:
    """score_order without the guard. What can be checked here is not taken on
    trust: the number has to be one of the five, a stale order is capped
    whatever the model said, and a case is kept only when portfolio.md has a
    heading by that name."""
    now = datetime.now(config.tz())
    head = [f"TODAY: {now:%Y-%m-%d %H:%M}", f"POSTED: {_posted(posted_at, now)}"]
    if payload.get("tier") == "b":
        head.append(f"STAGE 2 FLAG: {STAGE2_FLAGS.get(payload.get('reject'), STAGE2_FLAGS[None])}")
    order = {k: payload.get(k) for k in ("role", "stack", "budget", "description", "red_flags")}
    # Same window stage 2 and the draft read.
    user = (
        "\n".join(head)
        + f"\n\nORDER (parsed):\n{json.dumps(order, ensure_ascii=False, indent=1)}\n\n"
        f"ORIGINAL MESSAGE:\n{text[:4000]}"
    )
    # The same string on every call as long as the profile is unchanged, and it
    # goes first: a provider that caches prompt prefixes bills it once.
    prompt = SCORE_PROMPT.format(
        team=profile.team() or "(empty)",
        portfolio=profile.portfolio() or "(empty: judge by TEAM alone)",
    )
    data = await _json_call(cfg.model_score, prompt, user)
    n = _level(data.get("score"))
    if n is None:
        log.warning("score is not 1..5: %.100r", data.get("score"))
        return None
    stale = data.get("stale") in (True, "true")
    if stale:
        n = min(n, STALE_CAP)
    cases = _cited(data.get("cases"))
    summary = str(data.get("summary") or "").strip()[:SCORE_SUMMARY_CHARS]
    log.info("score %d/5%s, %d case(s)", n, " (stale)" if stale else "", len(cases))
    return {"n": n, "summary": summary, "cases": cases, "stale": stale}
