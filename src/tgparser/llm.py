"""Two-stage LLM pipeline over any OpenAI-compatible endpoint.

Stage 1 classifies a *batch* of bare messages (cheap model, no context) — one
request per ~20 messages instead of one per message. Stage 2 re-reads only the
survivors, this time with their preceding messages, and extracts fields.
"""

import json
import logging

from openai import AsyncOpenAI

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

Only development work counts: devops, frontend, backend, mobile, QA, data, \
Telegram bots, and any other software-development role. UI/UX and product \
design count only when bundled with frontend work. Never SMM, non-frontend \
design, SEO, targeting/ads specialists, or other non-dev roles.

Say yes for: freelance orders/project work, "ищу разработчика", project \
briefs, RFPs, and fragments that look like the start or continuation of one.
Say no for: freelancers advertising themselves, chatter, memes, job-seeker CVs, \
ads for courses or services, and any non-development role above. \
Full-time/office/in-house vacancies are ALWAYS no, even for a dev role — \
only orders or project-based engagements qualify.

Recall matters far more than precision: when in doubt, say yes.

Return JSON only: {"ids": [<id of every message that qualifies>]}"""

PARSE_PROMPT = """\
Extract the client's order from the CANDIDATE message. The PRECEDING messages are \
context from the same chat and may hold parts of the same order.

Return JSON only, with exactly these keys:
{
  "is_order":    true | false,
  "role":        "short role title, e.g. Backend-разработчик",
  "stack":       ["technology", ...],
  "budget":      "verbatim as stated, or null",
  "description": "2-4 sentence summary of the task",
  "red_flags":   ["concerns: no budget, unrealistic deadline, unpaid test task, vague scope"],
  "client":      "@username or null"
}
Set is_order false if, with context, this turns out not to be a client order.
Write role/description in the language of the original message."""


async def _json_call(model: str, system: str, user: str) -> dict:
    resp = await client().chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format={"type": "json_object"},
        temperature=0,
    )
    return json.loads(resp.choices[0].message.content or "{}")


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
    """Stage 2. Returns the parsed order, or None if it is not one after all."""
    ctx = "\n---\n".join(context[-cfg.context_size:]) or "(none)"
    user = f"PRECEDING MESSAGES:\n{ctx}\n\n=====\n\nCANDIDATE:\n{candidate[:4000]}"
    try:
        data = await _json_call(cfg.model_smart, PARSE_PROMPT, user)
    except Exception:
        log.exception("stage-2 failed")
        return None
    if not data.get("is_order"):
        return None
    return data
