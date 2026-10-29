"""LLM pipeline over OpenAI-compatible endpoints.

Stage 1 classifies a *batch* of bare messages (cheap model, no context) — one
request per ~20 messages instead of one per message. Stage 2 re-reads only the
survivors with their preceding messages, applies the strict criteria, and
extracts fields. Whatever fails those criteria is tiered down, never dropped.

Two more calls run only for orders that survived all of that and turned out to
be new. `score_order` is stage 3: how well the order fits this team, 1 to 5,
read against the profile in `core.profile`; only an order at SCORE_MIN or above
gets a card (`judged`). `draft_reply` is the first message to send the client:
the fixed template in REPLY_TEMPLATE, every slot filled from this particular
order. A staff vacancy gets `check_vacancy` instead of a score: remote, open to
where we work from, in our stack — or no card.

Every call runs on a chain of models (MODEL_* and config.links): free ones
first, a stable paid one last. One that is rate-limited or down is skipped
until it answers again, and the call goes to the next in line at once. Only
when none of them can take it does the call wait, the way it always did for
the one provider there used to be.
"""

import asyncio
import contextlib
import contextvars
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

from . import config, notify, profile, store
from .config import cfg

log = logging.getLogger(__name__)

_clients: dict[str, AsyncOpenAI] = {}

# The last answer a _json_call got in this task: {"model": who served it,
# "data": the object, as the caller goes on to shape it, "prompt": the version
# of the system prompt it answered}. The journal reads it after classify,
# parse, the score and the draft, which return only what the pipeline acts on. Per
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


_CLASSIFY = """\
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
briefs, RFPs, and fragments that look like the start or continuation of one. \
Also yes for a business owner or founder asking whom to hire, or which agency or \
freelancer to pick, to build or fix their own site, app or bot — a question \
like that is a client with a task, not chatter. A request that bundles SEO or \
marketing with building or rebuilding the site is yes for the build. A job \
listing of only a title, a company and a place is judged by the title alone.{yes}
Say no, even when unsure, for: freelancers or studios advertising themselves, \
portfolio and price-list posts, job-seeker CVs, course and channel ads, digests \
of several openings, chatter, memes, and any non-IT role above{non_it}. Also no for \
posts that promise money with no stated task ("лёгкий заработок", "подробности \
в личке").{no}

Within IT orders, recall matters more than precision: when a message might be a \
development order, say yes. That leniency never extends to the categories above.

Return JSON only: {{"ids": [<id of every message that qualifies>]}}"""

# Stage 1's word on staff vacancies follows DROP_REASONS: an IT vacancy is let
# through only while stage 2's `vacancy` is delivered (tier v), so a setup that
# drops them does not pay stage 2 to drop every one. Dropped, what the prompt
# says of vacancies is word for word what it said before they had a feed of
# their own.
CLASSIFY_PROMPT = _CLASSIFY.format(**{
    "yes": "", "non_it": "",
    "no": " Full-time/office/in-house vacancies are ALWAYS no, even for a dev \
role — only orders or project-based engagements qualify.",
} if "vacancy" in cfg.drop_reasons else {
    "yes": " Also yes for a vacancy in an IT role of any kind — employment on staff, \
full-time or part-time, office or remote: we offer such employers a contractor instead.",
    "non_it": " — a vacancy for one included", "no": "",
})

PARSE_PROMPT = """\
Extract the client's order from the CANDIDATE message. The PRECEDING messages are \
context from the same chat and may hold parts of the same order. POSTED IN, when \
present, names the board or thread the message was posted in: it is the setting, \
not part of the message, and never a source for "dev_evidence".

Stage 1 was deliberately loose, so most of what reaches you is not an order. You \
are the strict gate: apply the criteria below literally, never stretch them to fit.

QUALIFIES: a client with a concrete software task, looking to pay someone to build \
it — freelance orders, project work, fixed-term contracts (hourly, monthly or \
fixed-price, part-time or full-time), briefs, RFPs. Software development only: \
backend, frontend, mobile, devops, QA, data, Telegram bots, game dev, embedded, \
workflow automation and integrations (n8n, Make, Zapier, API and webhook glue). \
UI/UX and product design count only when bundled with the frontend work they belong to.

DOES NOT QUALIFY — pick the FIRST reason that applies and put it in "reject":
  "not_dev"    — the work is not software development: SMM, targeting and ads, \
copywriting, SEO, WhatsApp or Telegram mass-mailing, cold calls, account farming, \
standalone graphic or presentation design, marketplace/Avito management, manual \
data entry, moderation, support, sales. Building an automation or an integration \
FOR any of these is development and does not take this reason.
  "ad"         — advertising: a course or channel promo, a service offer, \
a roundup of other channels, an affiliate or referral post, and mass recruiting \
for AI-training, data-annotation or "remote tasks" platforms, whatever role it \
names ("Python developers wanted for AI Training, $50/hr").
  "self_promo" — a freelancer or studio advertising themselves, or a CV.
  "digest"     — several unrelated openings or offers from different employers \
or clients bundled into one post. It is not a single order, so it cannot be parsed \
as one, even if one entry looks like dev work. One company hiring for several \
roles is not a digest.
  "no_task"    — money, urgency or secrecy but no stated kind of work: "лёгкий \
заработок", "временная работа, высокая оплата", "подробности в личке". Classic bait. \
A post that names the IT role or the technology it hires for ("need a web \
developer, paid", "Go/Python freelance, remote", "Data Engineer, 12 months, \
$30/h") is not no_task however short it is: judge it by the other reasons, and \
when none applies it qualifies.
  "vacancy"    — a hire onto the client's own staff: an open-ended position paid \
as a salary, full-time or part-time, office or remote, with a probation period, \
benefits, an employment contract (трудоустройство, оформление по ТК) or a fixed \
schedule. Applies even to developer roles. NOT a vacancy: work for a set term or a \
set result — a project, an engagement of N weeks or months, hourly, per-task or \
fixed-price pay, a contract, contractor, freelance, B2B, ГПХ, самозанятый or ИП, \
outstaffing or subcontracting — even when it also says part-time, remote, monthly \
pay or "join our team". When unsure whether it is a staff job or an order, it is \
an order.
Set "reject" to null only when none of them applies.

"dev_evidence" must be a fragment copied VERBATIM out of the CANDIDATE or the \
PRECEDING messages that names the concrete thing to build, or the technology to \
build it with. Never paraphrase, never invent, never quote a bare role name on its \
own. If no such fragment exists in the text, return null — that by itself means \
this is not an order worth sending.

Return JSON only, with exactly these keys:
{
  "is_order":     true | false,
  "reject":       null | "not_dev" | "ad" | "self_promo" | "digest" | "no_task" | "vacancy",
  "dev_evidence": "verbatim fragment, or null",
  "title":        "what the client wants built, 3-8 words, e.g. Лендинг для тренера с формой заявок",
  "stack":        ["technology", ...],
  "budget":       "the stated amount cut to figure, currency and unit, e.g. 3000 ₽ за сайт, $750–1500 фикс; null when no amount is stated",
  "description":  "2-3 sentences: what to build and what to hand over",
  "red_flags":    ["concerns: unrealistic deadline, unpaid test task, vague scope"],
  "client":       "@username or null",
  "country":      "for a vacancy only: ISO code of the country it hires in, e.g. RU, BY, KZ; null for anything else, or when the vacancy does not say or hires worldwide"
}
Set is_order false only when the message is nobody trying to get work done at all: \
chatter, memes, news, questions, a job seeker's CV. Anything that IS an offer of \
work but fails the criteria keeps is_order true and carries a "reject" instead. \
A business owner asking how or whom to hire to build their own product is a \
client, not a question: is_order true.
A job listing of only a title, a company and a place (POSTED IN says it came \
from a job alert) is judged by its title: a contract, freelance, day-rate or \
fixed-term title is an order, any other IT title a vacancy. Its missing \
description is never "no_task" and never makes is_order false; title and \
description are then written from the title, the company and the place.
Write title, description and red_flags in Russian whatever the language of the \
original: a Russian-speaking team reads them. Never invent a budget figure; when \
the currency is neither rubles nor dollars, add the rough amount in dollars, e.g. \
"₹10 000 (≈ $115)". A missing budget is not a red flag — the card shows it anyway.
For a vacancy, "country" is where the job is: the city of the office, the labour \
law of the contract (ТК РФ, ТК РБ), the currency of the pay, the citizenship or \
residency asked for — as the vacancy itself says, never another post among the \
PRECEDING messages, and never the language it is written in: a foreign company \
hiring remotely, posted in Russian, is not RU. A move away ("релокация из РФ") or \
an exclusion ("кроме РФ") names the country it is not."""

# The first message to the client, line for line. Operators own this block:
# text outside <angle brackets> goes out word for word, each <slot> is filled
# from the order, and its note says what goes there. A change of wording or of
# who signs is a change here, not in the prompt below. No line continuations:
# every line here is a line of the message.
REPLY_TEMPLATE = """\
Hi <name>! I'm Artem from Nightloom Development, a team of four developers. <Деталь из их поста и где такое обычно ломается или как бы сделали: 1–2 живые фразы.>
<Необязательно: одна настоящая вещь по теме, одной фразой.> <Цифра, если пост просит цену; иначе: The first piece is fixed-price, so you can judge the work before the rest.>
<Один вопрос, на который отвечают одной строкой.>

Artem · nightloom-dev.com"""

# The template fixes the shape; this says how to fill it. The one fact a slot
# may add about the team comes from portfolio.md, the file stage 3 cites cases
# from, so a draft never mentions a project the team has not done.
REPLY_PROMPT = """\
You write the first message an outsourcing team sends a client who just posted \
the order below. It follows this template, line for line:

{template}

Text outside <angle brackets> is fixed: keep it word for word, and keep the \
line breaks and the blank line before the signature where they are. Fill each \
<slot> from THIS order; the client should feel it was written by someone who \
read their post, not pasted.
* <name> — the client's first name, when the post or the order's "client" \
gives one: "Ivan Petrov", a sign-off "— Mike", "I'm Sarah". A handle only when \
it plainly is a first name, and never with its "@" or "u/". No name: "Hi there!".
* The detail, line 1 after the intro — one concrete thing from their post, in their own terms, and \
where that kind of thing usually breaks or how we would build it. One or two \
sentences, spoken rather than brochure: something only a person who read this \
post could have written.
* The real thing, line 2 first — optional. One sentence about a PORTFOLIO project that is \
genuinely close to this order: what it does and its scale, in plain words. \
Nothing close — leave the slot out rather than stretch one. A project whose own \
note keeps it off the list for clients is never mentioned.
* The figure, line 2 last — only when the post asks for a price, a rate or a quote: our \
ballpark for the job as described, fixed-price, in the post's currency, one \
number or a narrow range. Any other post gets the fixed sentence about the \
first piece, word for word.
* The question, line 3 — exactly one, answerable in one line: the thing the post leaves \
open that most changes the estimate. Never ask what the post already answers \
— that is the tell of a mass-sent reply.

PORTFOLIO — the only projects the message may mention, one per "##" heading:
{portfolio}

Hard rules: no promised deadlines, no invented track record, no named past \
clients, never claim a technology this order does not call for, no links other \
than the signature, no emoji, no markdown. Plain text, under {max_chars} \
characters. Write in the language of the client's message: in English the fixed \
text is exactly the template's; in any other language it is translated \
faithfully, with "Nightloom Development" and the signature line left as they \
are. The parsed fields are in Russian for the team; they never decide the \
language of the reply.

Return JSON only: {{"reply": "<the message, newlines included>"}}"""

# Stage 3. Stages 1 and 2 decide whether a post is an IT order at all; neither
# knows who we are. This one does, and nothing else: the scale is anchored to
# conditions the model can check, because without them nearly everything comes
# back a 4, and what the team takes or refuses lives in the profile, not here.
# Only an order at SCORE_MIN reaches the feed, so a 5 is a checklist, and the
# facts it rests on come back as fields of their own: the code holds the number
# to them (_held) rather than trust that the model held itself to every line.
SCORE_PROMPT = """\
You are the last check before an order reaches the people who answer it. The \
stages before you already decided this is a real IT order; do not judge that \
again. Your question is a different one: how well does it fit THIS team, and is \
it still worth answering. Answer on a scale of 1 to 5, and be strict: a 5 is an \
order we would answer today, and nothing less is.

TEAM — who we are, what we build and with what, what we never take:
{team}

PORTFOLIO — projects we have done, one per "##" heading:
{portfolio}

THE SCALE. Pick the highest level whose every condition holds:
5 — answer it now. All of these hold:
  * the work is in a direction and a stack TEAM takes, and no part of it is \
something TEAM never takes;
  * the post states the scope of the work or lists its requirements: what to \
build and what it must do, enough to estimate;
  * it states a budget or a rate, and the work comes to at least ${budget_min} \
at it;
  * it was posted less than 24 hours before TODAY;
  * it is written in {languages};
  * nothing suggests the order is closed.
4 — ours, but a condition for a 5 is missing: no budget or one under \
${budget_min}, a vague scope, a post over a day old, another language.
3 — doable: we could build it, but it is off our core — part of the stack is not \
in TEAM, or the direction is one TEAM does not list — or it is ours with a real \
risk: an unrealistic deadline, an unpaid test task.
2 — unlikely: mostly a stack or a direction TEAM does not list, or a stale order.
1 — no: anything TEAM says it never takes, a budget under ${budget_floor}, a post \
over 3 days old, or an order that is clearly closed or filled.

FRESHNESS. TODAY and POSTED are given. The order is stale when a deadline in it \
has already passed, when it says the work is taken ("FILLED", "нашли", \
"закрыто", "неактуально", "found someone", "closed"), or when an urgent task \
("срочно", "сегодня", "ASAP") was posted days ago. A stale order scores 2 at most.

Judge only by the order, TEAM and PORTFOLIO. Never assume a technology TEAM does \
not list, never assume the client will pay more than stated, never read "DM me" \
or "details in private" as a scope. A STAGE 2 FLAG, when there is one, is what \
already made the order doubtful: weigh it against what TEAM says about it. The \
language of a post never tells the client's country.

TEAM may list what it takes in order of priority. When an order sits between two \
levels, the rank of its direction decides: near the top of that list it takes the \
higher level, near the bottom the lower one. The rank never moves an order further.

Return JSON only, keys in this order — the facts and the reasons first, the \
number last:
{{
  "fit":        ["what matches: direction, stack, domain"],
  "gaps":       ["what does not match TEAM: direction, stack, budget, scope"],
  "cases":      ["the exact '##' title of each close PORTFOLIO case, at most 2"],
  "never":      null | "what TEAM never takes that this order is, in Russian, e.g. WordPress, оплата долей",
  "scope":      true | false,
  "budget_usd": null | 750,
  "language":   "ISO 639-1 code of the language the post is written in, e.g. en",
  "stale":      true | false,
  "score":      1 | 2 | 3 | 4 | 5
}}
"scope" is true only when the post itself says what the work is: the thing to \
build, or a list of requirements. A bare role, a stack alone or "details in DM" \
is false. "budget_usd" is the amount the post states, in US dollars: a fixed \
budget as it is, the lower end of a range, a rate as what it comes to for the \
work the post describes (an hourly rate times the hours it names or the work \
plainly takes, a monthly rate for one month); null when the post states no \
amount, and never an amount it does not state. "fit" and \
"gaps" are what the person reading the card sees as the reason for the score: in \
Russian, two to four words each, at most three of each. "gaps" leaves out the \
order's own red_flags — the card shows those already."""

# The same last check for a staff vacancy, which is not scored: the team offers
# that employer a contractor, and the profile reads a staff role as 1/5. Whether
# its card goes out rests on three facts, each a field the code reads
# (_vacancy): remote, open to where we work from, and our stack.
VACANCY_PROMPT = """\
You are the last check before a staff vacancy reaches a team of contractors, who \
offer such employers to do the job as a contractor instead of a hire. The stages \
before you already decided this is an IT vacancy; do not judge that again. That \
it is a hire, full-time or part-time, is never held against it: that is the very \
job the team offers to do as a contractor. Read it for three facts, against TEAM.

TEAM — who we are, where we work from, what we build and with what:
{team}

Return JSON only:
{{
  "work":      "remote" | "hybrid" | "office" | "unknown",
  "closed":    null | "what shuts us out, in Russian, e.g. только США, W-2, гражданство США",
  "our_stack": true | false,
  "fit":       ["what matches TEAM: direction, stack"],
  "gaps":      ["what does not"]
}}
"work" is where the job is done, as the vacancy itself says: "remote" only for a \
fully remote role, "hybrid" for an office some days a week, "unknown" when it \
does not say. "closed" names what keeps out a contractor working from TEAM's \
countries: remote from one other country only ("US only", W-2 or 1099, "UK \
residents"), a citizenship or a security clearance asked for. An overlap of \
working hours is not that. Null when nothing does. "our_stack" is true when the \
role's main work is in a direction and a stack TEAM takes, and none of it is \
something TEAM never takes. "fit" and "gaps" in Russian, two to four words each, \
at most three of each."""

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
    whose text is lost cannot be rebuilt once profile/ has moved on."""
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

SCORE_LEVELS = config.SCORE_LEVELS
# Whatever the model put in "score", a stale order is never read as worth answering.
STALE_CAP = 2
# What a 5 has to have that the code can hold the model to (_held), and what
# makes a 1 whatever the model said. The money is in dollars, as "budget_usd"
# comes back; a post's age runs from when it was posted to when it is scored.
BUDGET_MIN_USD = 100
BUDGET_FLOOR_USD = 20
FRESH_FOR = 86400
OLD_AFTER = 3 * 86400
# The languages an order is read in, by the ISO 639-1 code stage 3 names.
LANGUAGES = {"en": "English", "ru": "Russian", "uk": "Ukrainian", "cs": "Czech"}
# What a model in the chain writes instead of the code it was asked for.
_LANGUAGE_NAMES = {"english": "en", "russian": "ru", "ukrainian": "uk", "czech": "cs",
                   "ua": "uk", "cz": "cs"}
# When set, an order is scored as if it were read this many seconds after it
# was posted rather than now: scripts/replay.py, whose captures are days old by
# the time they are replayed, and every one of them would score 1 for its age.
READ_AFTER: float | None = None
# A vacancy's "work" as the reason its card is held back.
WORK_HELD = {"hybrid": "гибрид", "office": "офис", "unknown": "удалёнка не указана"}
# fit and gaps go on the card whole: a model that writes paragraphs gets cut.
SCORE_REASONS = 3
SCORE_REASON_CHARS = 60
# What stage 3 and the draft are shown of stage 2's parse.
ORDER_FIELDS = ("title", "stack", "budget", "description", "red_flags")

REJECT_REASONS = ("not_dev", "vacancy", "ad", "self_promo", "digest", "no_task")

# What made stage 2 doubt an order, in the words stage 3 is shown. Every reason
# is here: which of them get delivered is DROP_REASONS. `vacancy` goes unused
# while it is tier v, which is never scored.
STAGE2_FLAGS = {
    "not_dev": "the work may not be software development",
    "vacancy": "a hire onto the client's own staff rather than an order",
    "ad": "may be advertising rather than an order",
    "self_promo": "may be a freelancer or a studio advertising themselves",
    "digest": "several unrelated openings in one post",
    "no_task": "money or urgency, but no stated deliverable",
    None: "no fragment of the text names the concrete thing to build",
}

# Reasons that mean "not work we take": dropped outright, never delivered — by
# default every one but `vacancy`, which is tier `v` and its own feed (see
# tier). Override with DROP_REASONS in the environment; the
# filtering happens here because this is where the reasons themselves are
# defined, so a typo in the variable is ignored rather than silently disabling
# a gate.
DROP_REASONS = frozenset(x for x in cfg.drop_reasons if x in REJECT_REASONS)

# Staff vacancies the team does not offer a contractor to: hired in Russia or
# Belarus. Their cards go to private chats only, never the vacancies' topics,
# marked with the name here. Orders from these countries are not touched.
PRIVATE_MARKETS = {"RU": "РФ", "BY": "Беларусь"}
# What a model in the chain writes instead of the code it was asked for.
_COUNTRY_NAMES = {"RUS": "RU", "RUSSIA": "RU", "РОССИЯ": "RU", "РФ": "RU",
                  "BLR": "BY", "BELARUS": "BY", "БЕЛАРУСЬ": "BY", "РБ": "BY"}
# A salary in rubles, Russian or Belarusian, right after the figure or apart
# from it. Not "рубеж", as in "за рубежом", and not "Ruby".
_RUBLES = re.compile(
    r"₽|(?<![^\W\d_])(?:(?:RUB|RUR|BYN)(?![^\W\d_])|руб(?:\.|л|(?![^\W\d_])))", re.IGNORECASE)


def _market(data: dict) -> str | None:
    """Which of PRIVATE_MARKETS a vacancy is in, as the card names it, or None.

    "country" is taken as a model writes it: a code, a name, a list of them. A
    salary in rubles decides only when it names none: a vacancy in Almaty paid
    in rubles is Kazakhstan's, and Kazakhstan's go to the topic."""
    raw = data.get("country")
    named = [str(c).strip().upper() for c in (raw if isinstance(raw, list) else [raw]) if c]
    for code in named:
        if market := PRIVATE_MARKETS.get(_COUNTRY_NAMES.get(code, code)):
            return market
    if not named and _RUBLES.search(str(data.get("budget") or "")):
        return "в рублях"
    return None

_WORD = re.compile(r"\w+")


def _flat(text: str) -> str:
    """Words only: a model that copies "n8n/Make" as "n8n / Make", swaps a
    non-breaking hyphen for a plain one or drops the **markdown** around a
    phrase has still quoted it."""
    return " ".join(_WORD.findall(text.lower()))


def tier(data: dict, haystack: str) -> str:
    """'a' for the clean feed, 'b' for everything doubtful, 'v' for a staff
    vacancy: the topics bound with /bind vacancies and nowhere else — the team
    offers that employer a contractor instead of a hire. Never scored or drafted
    for: SCORE_TIERS and REPLY_TIERS take only 'a' and 'b'.

    Nothing is dropped here — stage 1 already runs recall-first, and a rejected
    message still goes to the operator's private chat. The verbatim quote is the
    part a model cannot fake: a WhatsApp-blast ad or an "easy money" post has no
    buildable deliverable to cite, so it lands in b no matter how confident the
    wording was.
    """
    if data.get("reject") == "vacancy":
        return "v"
    if data.get("reject") in REJECT_REASONS:
        return "b"
    quote = _flat(str(data.get("dev_evidence") or ""))
    return "a" if len(quote) >= 8 and quote in _flat(haystack) else "b"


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
        f"{alarm.fails} ошибок подряд. {_what_waits(gate, spec)}\n\n"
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


def _what_waits(gate: "_Gate", spec: str | None = None) -> str:
    """What the admins are told happens meanwhile — which depends on what the
    model is for: the posts wait for the two stages, the cards do not wait for
    the score or the draft."""
    if (spec or gate.model) in (cfg.model_cheap, cfg.model_smart):
        text = (
            f"Разбор ждёт, сообщения не теряются: в очереди {store.pending_count()}. "
            "Продолжу сам, как только LLM ответит."
        )
    else:
        text = "Карточки уходят без оценки и черновика, пока модель не ответит."
    if (spec or gate.model) == cfg.model_score and (cfg.score_min > 1 or cfg.vacancy_check):
        # The score runs on stage 2's chain unless MODEL_SCORE says otherwise.
        text += " Карточки без оценки или проверки идут только в личку, не в ветки."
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
        "• " + html.escape(f"{one} — {_gate(one).error}" if _gate(one).error else str(one)) + "\n"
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
        "• " + html.escape(f"{other} — {_gate(other).error or 'на паузе'}") + "\n" for other in free
    ) + "→ резерв: " + html.escape(", ".join(reserves))
    await notify.alert(
        f"🟡 <b>Бесплатные модели не отвечают {int((now - min(_on_reserve.values())) // 60)}"
        " мин</b> — работаю на резерве, это платно.\n\n"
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
    if _certain(exc) or isinstance(exc, openai.APIConnectionError):  # timeouts included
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
    if isinstance(exc, openai.APITimeoutError):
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
    the paid one the score runs on, and one model's outage must not pause the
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


def _reserve_up(chain: tuple[config.Link, ...], refused: dict, now: float) -> bool:
    """Whether the last link could take this request now. Half a budget is
    kept for it only then: a reserve out of credits used to keep it all the
    same, and the free models in front, up and idle, never got the request."""
    return chain[-1] not in refused and _usable(_gate(chain[-1]), now)


def _open(chain: tuple[config.Link, ...], refused: dict, free_until: float | None,
          now: float, busy: frozenset | set = frozenset()) -> list[config.Link]:
    """The links this request may still go to: not the ones that refused it or
    are asked it already (see _race), and not the free ones once their half of
    a budget is spent — while the reserve it is kept for can take it. Nor,
    within that half, the reserve while a free model is still out with the
    request: it is paid, and asked only once the free ones are."""
    closed = free_until is not None and now >= free_until and _reserve_up(chain, refused, now)
    held = free_until is not None and now < free_until and bool(set(busy) - {chain[-1]})
    return [one for one in chain if one not in refused and one not in busy
            and (not closed if one != chain[-1] else not held)]


async def _pick(
    chain: tuple[config.Link, ...], avoid: frozenset, refused: dict, free_until: float | None,
    patience: list, busy: frozenset | set = frozenset(),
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
    keeps that moment across the calls of one request; None then. `busy` is
    the links another lane of the same request is waiting on (see _race).
    """
    while True:
        now = time.monotonic()
        candidates = _open(chain, refused, free_until, now, busy)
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
        if free_until is not None and now < free_until and candidates[0] != chain[-1]:
            # The free ones close then, and the reserve may be the one to wait for.
            until = free_until if until is None else min(until, free_until)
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


class _Idle(Exception):
    """A lane of a hedged request with no model left to ask: every one the
    request may still go to is out with another lane (see _race)."""


async def _request(
    spec: str, *, avoid: frozenset = frozenset(), free_until: float | None = None,
    refused: dict | None = None, busy: set | None = None,
    judge: Callable[[object, config.Link], None] | None = None, **kw,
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
    `free_until` ends the free models' share of a budget: past it, only the
    last one is asked, and until then none of them may take longer — while
    the reserve is there to take the rest (_reserve_up).

    `refused`, `busy` and `judge` make this one lane of a hedged request
    (see _race): what the request was refused and which models it is out
    with are shared by the lanes, a model is never cut short for a reserve
    that is asked alongside it anyway, and `judge` raises JSONDecodeError for
    an answer that is no good — that model refused the request, and the lane
    goes on to the next instead of handing the answer back.
    """
    chain = config.links(spec)
    started = {one: _gate(one).answered for one in chain}
    refused = {} if refused is None else refused
    patience: list = [None]
    streak = 0
    while True:
        one, probe = await _pick(chain, avoid, refused, free_until, patience, busy or frozenset())
        if one is None:
            if not refused:
                raise _Idle()
            raise list(refused.values())[-1]
        gate = _gate(one)
        provider = cfg.providers[one.provider]
        call = dict(kw, model=one.model)
        if not gate.json_mode:
            call.pop("response_format", None)
        capped = False
        if busy is not None:
            busy.add(one)
        try:
            if (free_until is not None and one != chain[-1] and busy is None
                    and _reserve_up(chain, refused, time.monotonic())):
                # The reserve keeps its half of the budget whatever this one does.
                call["timeout"] = min(provider.timeout, max(1.0, free_until - time.monotonic()))
                capped = call["timeout"] < provider.timeout
            resp = await client(one.provider).chat.completions.create(**call)
        except Exception as exc:
            if "response_format" in call and _no_json_mode(exc):
                gate.json_mode = False
                if probe:
                    gate.up()
                log.warning("%s refuses response_format, asking it without: %.200s", one, exc)
                continue
            impatient = capped and isinstance(exc, openai.APITimeoutError)
            if (not _outage(exc) or (not _certain(exc) and gate.answered > started[one])
                    or impatient):
                if one != chain[-1] and not impatient:
                    # Too slow for one call's budget is not refusing it.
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
            if judge is not None:
                try:
                    judge(resp, one)
                except json.JSONDecodeError as exc:
                    refused[one] = exc
                    continue
            return resp, one
        finally:
            if busy is not None:
                busy.discard(one)
            if probe:
                gate.probing = False
                _changed()
        gate.error = _brief(failure)
        if _permanent(failure):
            gate.gone = failure.status_code
        now = time.monotonic()
        if busy or any(_usable(_gate(other), now)
                       for other in _open(chain, refused, free_until, now, busy or frozenset())
                       if other != one):
            # Somewhere else to go — or another lane still waiting on its
            # model: this model's trouble costs the call nothing, and is only
            # news when it will not pass by itself.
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


async def _race(
    spec: str, after: float, *, avoid: frozenset, free_until: float | None,
    judge: Callable[[object, config.Link], None], **kw,
) -> tuple[object, config.Link]:
    """_request for a call with a deadline: a model that has not answered in
    `after` seconds is left to go on, and the request goes to the next one as
    well — a lane each, sharing what the request was refused and which models
    it is out with, so no model is asked it twice. The first answer `judge`
    lets through wins, and the other lanes are called off.

    The same score takes a free NIM model three seconds in the morning and a
    minute in the evening. Asked one at a time, the first model to hang used
    up the whole budget while the next one, idle, would have answered in four;
    cutting each short instead would lose the ones that are slow but working.
    The reserve joins the moment the free half of the budget is spent, however
    long ago the last lane started. A lane that runs out of models ends; when
    the last one does with a model still open — paused, say — another starts
    and waits for it, as a lone request would. Stalled from a lane ends it all
    once no other is left, as it would a request asked one model at a time.
    """
    chain = config.links(spec)
    refused: dict = {}
    busy: set = set()
    lanes: set[asyncio.Task] = set()
    last: BaseException | None = None
    # When the last lane started, and when to look for the next one to start:
    # `after` on, and `after` again whenever there was nothing to start.
    begun = check = 0.0

    def lane() -> None:
        nonlocal begun, check
        begun = time.monotonic()
        check = begun + after
        lanes.add(asyncio.ensure_future(_request(
            spec, avoid=avoid, free_until=free_until, refused=refused, busy=busy, judge=judge, **kw,
        )))

    lane()
    try:
        while True:
            now = time.monotonic()
            wake = min(check, free_until) if free_until is not None and now < free_until else check
            done, _ = await asyncio.wait(lanes, timeout=max(0.0, wake - now),
                                         return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                lanes.discard(task)
                if (exc := task.exception()) is None:
                    return task.result()
                if not isinstance(exc, _Idle):
                    last = exc
            now = time.monotonic()
            spare = _open(chain, refused, free_until, now, busy)
            if not lanes:
                if not spare or isinstance(last, Stalled):
                    raise last if last is not None else _Idle()
                lane()
            elif now >= check or (free_until is not None and begun < free_until <= now):
                if any(_usable(_gate(one), now) for one in spare):
                    lane()
                else:
                    check = now + after
    finally:
        for task in lanes:
            task.cancel()
        await asyncio.gather(*lanes, return_exceptions=True)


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
    """The text of the first choice, without the thinking in front of it.

    No choices, or nothing in them — a reasoning model out of tokens, a content
    filter, a route that answered 200 with an error inside — is no answer, and
    is retried like one. It used to read as "{}": no ids, so a whole batch of
    "no" from stage 1, and "not an order" from stage 2.
    """
    choices = getattr(resp, "choices", None) or []
    message = getattr(choices[0], "message", None) if choices else None
    content = getattr(message, "content", None)
    if isinstance(content, str) and "</think>" in content:
        # The braces of a thought would otherwise be dug out as the answer.
        # Some templates open the <think> in the prompt, so only its end is
        # sure to be here: the answer is what comes after the last one.
        content = content.rsplit("</think>", 1)[1]
    elif isinstance(content, str) and "<think>" in content:
        # Still open at the end: it ran out of tokens thinking, and said nothing.
        content = content.split("<think>", 1)[0]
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
    spec: str, system: str, user: str, *, check: Callable[[dict], bool] | None = None,
    budget: float | None = None,
) -> dict:
    """One JSON object from the chain `spec`, shaped the way `check` wants it.

    A request that gets no usable answer — no JSON, a refusal, an outage that
    turned out to be its own — is tried _JSON_ATTEMPTS times and then raised.
    An answer with no JSON from a model with another behind it sends the next
    try to that one: a free model that could not do it once at temperature 0
    will not do it the second time either. Stalled is raised at once: the
    stage looks down, and the post is better off set aside than held here
    (see pipeline._setback).

    `budget` is the time the caller gives the whole call. Half of it is kept
    for the last model in the chain, so a free one that hangs cannot use it up,
    and the models are asked in a race (_race) unless LLM_HEDGE_AFTER is 0.
    """
    chain = config.links(spec)
    free_until = time.monotonic() + budget / 2 if budget and len(chain) > 1 else None
    hedge = cfg.llm_hedge_after if free_until is not None else 0.0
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
        if check is not None and not check(data):
            raise json.JSONDecodeError("not the object asked for", raw, 0)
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

    def judge(resp: object, one: config.Link) -> None:
        # In a race a model whose answer is no good has refused the request,
        # and the lanes still out go on rather than be called off for it.
        try:
            parsed(resp)
        except json.JSONDecodeError as exc:
            no_json(one, _served(one, resp), exc)
            raise

    for attempt in range(_JSON_ATTEMPTS):
        # Named before the call: httpx raises JSONDecodeError of its own when a
        # provider answers with a non-JSON body, and that lands in the handler
        # below with none of these assigned.
        one, served_by = None, spec
        try:
            if hedge:
                resp, one = await _race(spec, hedge, avoid=frozenset(avoid), free_until=free_until,
                                        judge=judge, **ask)
            else:
                resp, one = await _request(spec, avoid=frozenset(avoid), free_until=free_until, **ask)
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
            elif not hedge:
                log.warning("%s (attempt %d/%d) returned no JSON: %s: %.200r",
                            served_by, attempt + 1, _JSON_ATTEMPTS, exc.msg, exc.doc)
            # A race that ends on one has said so already, model by model.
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
        last_answer.set({"model": served_by, "data": data, "prompt": _remember(system)})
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
            cfg.model_cheap, CLASSIFY_PROMPT, numbered, check=lambda d: _ids(d) is not None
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


def _verdict(data: dict) -> bool:
    return data.get("is_order") in (True, False, "true", "false")


def shown(context: Sequence[str]) -> Sequence[str]:
    """The preceding messages stage 2 is shown: the last CONTEXT_SIZE. A slice
    from -0 is the whole tuple, so CONTEXT_SIZE=0 has to be spelled out: it
    means none, not all."""
    return context[-cfg.context_size:] if cfg.context_size > 0 else ()


async def parse(context: Sequence[str], candidate: str, about: str = "") -> dict | None:
    """Stage 2. The strict gate: same criteria stage 1 lists, applied for real,
    plus a tier. None only when the message is not an offer of work at all.

    Raises when there is no verdict to be had. The caller must not read that
    as "not an order" — that is how a night of rate limits once went into
    "мимо" as a column of non-orders: the post is set aside and tried again.
    """
    ctx = "\n---\n".join(shown(context)) or "(none)"
    message = f"PRECEDING MESSAGES:\n{ctx}\n\n=====\n\nCANDIDATE:\n{candidate[:4000]}"
    user = f"POSTED IN: {about}\n\n{message}" if about else message
    data = await _json_call(cfg.model_smart, PARSE_PROMPT, user, check=_verdict)
    # A reason says the model took it for an offer of work, whatever is_order
    # says: the prompt keeps is_order true for anything that fails the
    # criteria, and a model that answers false and "vacancy" at once has named
    # the vacancy. Read as None, it lost the vacancy's card.
    if data.get("is_order") in (False, "false") and data.get("reject") not in REJECT_REASONS:
        return None
    if data.get("reject") not in REJECT_REASONS:
        data["reject"] = None
    # Lists of strings from here on, whatever came back: a stack sent as a dict
    # of areas once made the card raise on every retry, for the order's week.
    for key in ("stack", "red_flags"):
        raw = data.get(key)
        data[key] = [str(x) for x in raw] if isinstance(raw, list) else [str(raw)] if raw else []
    # Checked against the messages as the model was shown them, so a quote it
    # "found" outside the truncated window counts as not found — and without
    # the POSTED IN line, which is the same words on every post from a board.
    data["tier"] = tier(data, message)
    # Ours to write, never the model's: a "market" of its own would route the
    # card (notify.deliver) and head it, and a "score", a "check", a "reply",
    # "hidden" or "unjudged" would stand for the call the pipeline makes, or
    # decide where the card goes.
    for key in ("market", "score", "check", "reply", "hidden", "unjudged"):
        data.pop(key, None)
    if data["tier"] == "v" and (market := _market(data)):
        data["market"] = market
    return data


def reply_prompt() -> str:
    """The draft's system prompt, as it goes out now."""
    return REPLY_PROMPT.format(
        template=REPLY_TEMPLATE,
        portfolio=profile.portfolio() or "(empty: leave the optional line out)",
        max_chars=cfg.reply_max_chars,
    )


def score_prompt() -> str:
    """Stage 3's system prompt, as it goes out now. The same string on every
    call as long as the profile is unchanged, and it goes first: a provider
    that caches prompt prefixes bills it once."""
    names = list(LANGUAGES.values())
    return SCORE_PROMPT.format(
        team=profile.team() or "(empty)",
        portfolio=profile.portfolio() or "(empty: judge by TEAM alone)",
        budget_min=BUDGET_MIN_USD, budget_floor=BUDGET_FLOOR_USD,
        languages=", ".join(names[:-1]) + " or " + names[-1],
    )


def vacancy_prompt() -> str:
    """The vacancy check's system prompt, as it goes out now: the profile, and
    the same string every time, like the score's."""
    return VACANCY_PROMPT.format(team=profile.team() or "(empty)")


def prompts() -> dict[str, str]:
    """Every system prompt as this process would send it now, by name."""
    return {"classify": CLASSIFY_PROMPT, "parse": PARSE_PROMPT, "score": score_prompt(),
            "vacancy": vacancy_prompt(), "reply": reply_prompt()}


async def draft_reply(payload: dict, text: str) -> str | None:
    """A ready-to-send first message to the client, or None.

    Called once per *new* order, after dedup — a repost costs nothing here. The
    model is given both the parsed fields and the original message: the fields
    say what the task is, the raw text is where the client's own wording, their
    name and the one question worth asking actually live. The shape is fixed by
    REPLY_TEMPLATE; what goes into each slot is the model's call.
    """
    if not cfg.reply_tiers:
        return None
    # "client" too: the post's author when the text names nobody, and the
    # template opens with the client's name.
    order = {k: payload.get(k) for k in (*ORDER_FIELDS, "client")}
    # Same window stage 2 reads: the detail the reply picks up and the question
    # it must not ask can sit anywhere in a long brief.
    user = (
        f"ORDER (parsed):\n{json.dumps(order, ensure_ascii=False, indent=1)}\n\n"
        f"ORIGINAL MESSAGE:\n{text[:4000]}"
    )
    try:
        data = await asyncio.wait_for(
            _json_call(cfg.model_reply, reply_prompt(), user, budget=cfg.reply_timeout),
            cfg.reply_timeout,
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
    log.info("reply draft: %d chars", len(draft))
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


def _reasons(raw: object) -> list[str]:
    """fit or gaps as the card shows them: short strings, a few of them."""
    items = (str(x).strip()[:SCORE_REASON_CHARS] for x in raw) if isinstance(raw, list) else ()
    return [x for x in items if x][:SCORE_REASONS]


async def score_order(payload: dict, text: str, posted_at: int = 0) -> dict | None:
    """Stage 3: how well a new order fits the team, as {"n": 1..5, "fit": [str],
    "gaps": [str], "cases": [str], "stale": bool, "held": [str]} — `held` is
    why the facts kept it from a 5, or made it a 1. None when it could not be
    scored — and then the card goes to private chats only (judged).

    Called once per *new* order, before draft_reply — which is asked only for a
    card the score lets out — and with the same contract: never raises,
    whatever breaks — the provider, the answer, the profile on disk — and a
    provider that hangs loses the score, not the order.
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
    trust: the number has to be one of the five, the facts a 5 rests on hold it
    back (_held), a stale order is capped whatever the model said, and a case
    is kept only when portfolio.md has a heading by that name."""
    now = datetime.now(config.tz())
    if READ_AFTER is not None and posted_at > 0:
        now = datetime.fromtimestamp(posted_at + READ_AFTER, config.tz())
    head = [f"TODAY: {now:%Y-%m-%d %H:%M}", f"POSTED: {_posted(posted_at, now)}"]
    if payload.get("tier") == "b":
        head.append(f"STAGE 2 FLAG: {STAGE2_FLAGS.get(payload.get('reject'), STAGE2_FLAGS[None])}")
    order = {k: payload.get(k) for k in ORDER_FIELDS}
    # Same window stage 2 and the draft read.
    user = (
        "\n".join(head)
        + f"\n\nORDER (parsed):\n{json.dumps(order, ensure_ascii=False, indent=1)}\n\n"
        f"ORIGINAL MESSAGE:\n{text[:4000]}"
    )
    data = await _json_call(cfg.model_score, score_prompt(), user, budget=cfg.score_timeout)
    n = _level(data.get("score"))
    if n is None:
        log.warning("score is not 1..5: %.100r", data.get("score"))
        return None
    cap, held, again = _held(data, payload, posted_at, now.timestamp())
    stale = data.get("stale") in (True, "true")
    if stale:
        # Closed, or a deadline gone: about the order, whatever copy says it.
        cap, again = min(cap, STALE_CAP), None
    if cap >= cfg.score_min:
        # The facts did not put it under the minimum: if it is hidden, the
        # model's own number did, and another copy of it would score the same.
        again = None
    n = min(n, cap)
    cases = _cited(data.get("cases"))
    log.info("score %d/5%s, %d case(s)%s", n, " (stale)" if stale else "", len(cases),
             f", held: {', '.join(held)}" if held else "")
    return {"n": n, "fit": _reasons(data.get("fit")), "gaps": _reasons(data.get("gaps")),
            "cases": cases, "stale": stale, "held": held, "again": again}


# What a model writes for "nothing" when it was asked for null: the reason is
# a word it chose, so a word that says there is none must not read as one.
_NOTHING = frozenset({
    "null", "none", "nil", "no", "n/a", "na", "false", "nothing", "-", "—",
    "нет", "нету", "ничего", "отсутствует", "отсутствуют", "не применимо",
    "нет ограничений", "без ограничений", "ограничений нет",
})


def _said(raw: object) -> str:
    """A field the model fills with a reason or null, as the reason, or "". A
    model writes its null in words often enough, and its reason as a list."""
    if isinstance(raw, list):
        raw = ", ".join(str(x).strip() for x in raw if x and str(x).strip())
    word = raw.strip() if isinstance(raw, str) else ""
    bare = word.strip(" .!;:\"'«»()").lower()
    return "" if bare in _NOTHING else word[:SCORE_REASON_CHARS]


# The first figure in a budget written as text, its separators and a "k" or
# "тыс" after it included.
_FIGURE = re.compile(r"(\d[\d.,]*)(k|к|тыс)?", re.IGNORECASE)
# Groups of three after a separator: a thousands separator, whichever it is.
_GROUPED = re.compile(r"\d{1,3}(?:([.,])\d{3})(?:\1\d{3})*")


def _usd(raw: object) -> float | None:
    """budget_usd as a number of dollars, or None. A figure sent as text still
    counts the way a person reads it — "$1,500", "1 500", "€1.500", "$5k",
    "2.5k", the low end of "500–1000" — and True does not."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        found = _FIGURE.search(raw.replace(" ", "").replace("\u00a0", ""))
        if not found:
            return None
        digits = found.group(1).rstrip(".,")
        if _GROUPED.fullmatch(digits):
            value = float(re.sub(r"[.,]", "", digits))
        elif "," in digits and "." in digits:
            # The last one is the decimal point: 1,500.50 and 1.500,50 alike.
            point = max(digits.rfind(","), digits.rfind("."))
            value = float(re.sub(r"[.,]", "", digits[:point]) + "." + digits[point + 1:])
        else:
            value = float(digits.replace(",", "."))
        raw = value * 1000 if found.group(2) else value
    return float(raw) if isinstance(raw, int | float) and raw >= 0 else None


def _language(raw: object) -> str:
    """The ISO 639-1 code stage 3 named, however it named it: "en-US", "English"."""
    code = str(raw or "").strip().lower().replace("_", "-").split("-")[0]
    return _LANGUAGE_NAMES.get(code, code)


def _held(data: dict, payload: dict, posted_at: int, now: float
          ) -> tuple[int, list[str], str | None]:
    """The highest score the facts allow, why it is no higher, and whether
    another copy of the same order could do better.

    1 for what is never answered: what the model itself named as never taken,
    a post over OLD_AFTER, pay in rubles, a budget under BUDGET_FLOOR_USD. 4 for
    an order short of a 5: no scope, a budget that is not there or is under
    BUDGET_MIN_USD, a post over FRESH_FOR or of unknown age, a language not in
    LANGUAGES. The budget has to be one stage 2 found in the text too: a figure
    only stage 3 saw is a guess, and so is one it could not put in dollars.

    The last is "age" when only the post's age held it back — a fresh copy of
    the same words may pass — and "copy" when its scope or its budget did too,
    which a reworded copy may add; None when anything about the order itself
    did. A hidden order is no fold target for such a copy (store._FOLDABLE)."""
    age = now - posted_at if posted_at > 0 else None
    usd = _usd(data.get("budget_usd"))
    budget = bool(payload.get("budget"))
    # What the order is, whichever copy of it was read.
    never = [x for x in (_said(data.get("never")),) if x]
    if _RUBLES.search(str(payload.get("budget") or "")):
        never.append("оплата в рублях")
    if budget and usd is not None and usd < BUDGET_FLOOR_USD:
        never.append(f"бюджет под ${BUDGET_FLOOR_USD}")
    foreign = ([] if _language(data.get("language")) in LANGUAGES
               else [f"язык: {_said(data.get('language')) or 'не определён'}"])
    # What this copy lacks, which a fuller one may not.
    copy = []
    if data.get("scope") not in (True, "true"):
        copy.append("нет объёма работ")
    if not budget or usd is None:
        copy.append("бюджет не назван")
    elif usd < BUDGET_MIN_USD:
        copy.append(f"бюджет под ${BUDGET_MIN_USD}")
    # How long ago this copy was posted, which a fresher one was not.
    old = age is not None and age > OLD_AFTER
    late = ([f"старше {OLD_AFTER // 86400} дней"] if old
            else ["время поста неизвестно"] if age is None
            else ["пост старше суток"] if age >= FRESH_FOR else [])
    again = None if never or foreign else "copy" if copy else "age" if late else None
    if never or old:
        # What makes it a 1 is all the card needs to say.
        return 1, never + (late if old else []), again
    held = copy + late + foreign
    return (4 if held else 5), held, again


async def check_vacancy(payload: dict, text: str) -> dict | None:
    """The last check for a new staff vacancy, as {"ok": bool, "work": str,
    "held": [str], "fit": [str], "gaps": [str]}: ok when it is remote, open to
    where we work from and in our stack. None when it could not be checked —
    and then the card goes to private chats only (judged).

    The same contract as score_order: never raises, and a provider that hangs
    loses the check, not the card."""
    try:
        return await asyncio.wait_for(_vacancy(payload, text), cfg.score_timeout)
    except TimeoutError:
        log.warning("vacancy check timed out after %ss", cfg.score_timeout)
    except Exception:
        log.exception("vacancy check failed")
    return None


async def _vacancy(payload: dict, text: str) -> dict | None:
    """check_vacancy without the guard. The model reports the facts; whether
    they let the card out is decided here."""
    order = {k: payload.get(k) for k in ORDER_FIELDS}
    user = (f"VACANCY (parsed):\n{json.dumps(order, ensure_ascii=False, indent=1)}\n\n"
            f"ORIGINAL MESSAGE:\n{text[:4000]}")
    data = await _json_call(cfg.model_score, vacancy_prompt(), user, budget=cfg.score_timeout)
    work = str(data.get("work") or "").strip().lower()
    if work not in ("remote", *WORK_HELD):
        work = "unknown"
    held = [WORK_HELD[work]] if work != "remote" else []
    if closed := _said(data.get("closed")):
        held.append(closed)
    if data.get("our_stack") not in (True, "true"):
        held.append("не наш стек")
    log.info("vacancy check: %s", ", ".join(held) or "fits")
    return {"ok": not held, "work": work, "held": held,
            "fit": _reasons(data.get("fit")), "gaps": _reasons(data.get("gaps"))}


def judged(payload: dict) -> bool | None:
    """Whether a card clears the last check: True to deliver it, False to keep
    it from every chat, None when the score or the check that decides could not
    be had. A card judged None goes to private chats only (notify.deliver): the
    feed gets nothing the check did not pass, and nothing is lost for it."""
    if payload.get("tier") == "v":
        if not cfg.vacancy_check:
            return True
        check = payload.get("check")
        return bool(check.get("ok")) if isinstance(check, dict) else None
    if payload.get("tier", "a") not in cfg.score_tiers or cfg.score_min <= 1:
        return True
    n = (payload.get("score") or {}).get("n")
    return n >= cfg.score_min if isinstance(n, int) and not isinstance(n, bool) else None


def held_back(payload: dict) -> str:
    """Why judged() kept a card from every chat, for the card /last draws and
    the journal: in Russian, a line."""
    if payload.get("tier") == "v":
        return ", ".join((payload.get("check") or {}).get("held") or []) or "не прошла проверку"
    n = (payload.get("score") or {}).get("n")
    return f"оценка {n}/5, в ленту идут от {cfg.score_min}/5"
