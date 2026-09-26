"""Try every model the chains name before the posts depend on it, read-only.

    set -a; . ./.env; set +a                   # the provider keys, as the bot reads them
    uv run python scripts/llmprobe.py           # every model in MODEL_*
    uv run python scripts/llmprobe.py nim:deepseek-ai/deepseek-v4.1-flash openrouter:openai/gpt-4o
    uv run python scripts/llmprobe.py --burst 60 nim:deepseek-ai/deepseek-v4.1-flash

For each model, first whether its provider still lists it: `GET /models` needs
no key, and a model NIM has retired shows up here before the first request
gets a 410 for it. Then one short request the way core.llm makes it — JSON
mode, temperature 0 — and when JSON mode is refused, again without. Printed:
how long it took, whether the answer parsed, whether the model thought out
loud first, the tokens, the model the provider says answered, and every
rate-limit header on the way back. An error prints its status, those headers
and the body: the body is where OpenRouter puts its reset, and what core.llm
reads it from.

--burst N sends N requests to each model at once and counts what came back:
the free tier's real limit, and what its 429 looks like — Retry-After or not.
Every request is billed like any other, so name the free models, not the chain.

Nothing is written anywhere: no database, no queue, no Telegram. Exits 1 when
any model did not give the answer asked for, or is not in its provider's list.
"""

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path

import aiohttp
import openai
from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tgparser.core import config, llm  # noqa: E402
from src.tgparser.core.config import cfg  # noqa: E402

PROMPT = [
    {"role": "system", "content": 'Answer in JSON only: {"ids": [<the numbers of the messages'
                                  ' that ask to hire a developer>]}'},
    {"role": "user", "content": "### 0\nИщу разработчика Telegram-бота на aiogram, бюджет 500$\n\n"
                                "### 1\nВсем привет, как дела?"},
]
# Rate-limit headers under the names providers actually use.
LIMIT_HEADERS = ("retry-after", "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
                 "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
                 "x-ratelimit-reset-requests", "x-ratelimit-limit-tokens",
                 "x-ratelimit-remaining-tokens")


def limits(headers) -> str:
    found = [f"{name}={headers[name]}" for name in LIMIT_HEADERS if headers.get(name) is not None]
    return ", ".join(found) or "no rate-limit headers"


async def listed(session: aiohttp.ClientSession, provider: config.Provider) -> set[str] | None:
    """The model ids the provider lists, or None when it would not say."""
    try:
        async with session.get(f"{provider.base_url.rstrip('/')}/models",
                               timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                print(f"  {provider.name}: /models answered {resp.status}")
                return None
            return {m.get("id") for m in (await resp.json()).get("data", [])}
    except Exception as exc:
        print(f"  {provider.name}: /models failed: {type(exc).__name__}: {exc}")
        return None


def client(provider: config.Provider) -> AsyncOpenAI:
    return AsyncOpenAI(base_url=provider.base_url, api_key=provider.api_key or "none",
                       timeout=provider.timeout, max_retries=0)


async def ask(api: AsyncOpenAI, model: str, json_mode: bool):
    """One request: (seconds, raw response or None, error or None)."""
    extra = {"response_format": {"type": "json_object"}} if json_mode else {}
    started = time.monotonic()
    try:
        raw = await api.chat.completions.with_raw_response.create(
            model=model, messages=PROMPT, temperature=0, **extra,
        )
        return time.monotonic() - started, raw, None
    except Exception as exc:
        return time.monotonic() - started, None, exc


def report_error(exc: BaseException) -> None:
    if isinstance(exc, openai.APIStatusError):
        print(f"  ✗ {exc.status_code} {type(exc).__name__} · {limits(exc.response.headers)}")
        print(f"    body: {json.dumps(exc.body, ensure_ascii=False)[:600]}")
        if (reset := llm._reset_after(exc)) is not None:
            print(f"    core.llm reads the reset as {reset:.0f}s away")
        what = (
            f"{llm.PERMANENT[exc.status_code]} — will not pass by itself: the chain goes"
            " around it and the admins hear at once; a lone model waits for a fix"
            if exc.status_code in llm.PERMANENT else
            "the account or a limit — the next model takes the call; a lone one waits it out"
            if llm._certain(exc) else
            "an outage, maybe this request's — the next model takes the call"
            if llm._outage(exc) else
            "refuses this request alone — it goes to the next model, nothing is paused"
        )
        print(f"    core.llm: {what}")
    else:
        print(f"  ✗ {type(exc).__name__}: {exc}")


async def once(one: config.Link) -> bool:
    """One request to `one`, reported. True when it gave the answer asked for."""
    provider = cfg.providers[one.provider]
    api = client(provider)
    seconds, raw, exc = await ask(api, one.model, json_mode=True)
    if exc is not None and llm._no_json_mode(exc):
        print(f"  JSON mode refused ({exc.status_code}): core.llm asks it without from then on")
        seconds, raw, exc = await ask(api, one.model, json_mode=False)
    if exc is not None:
        report_error(exc)
        return False
    try:
        resp = raw.parse()
        text = (resp.choices[0].message.content if resp.choices else None) or ""
    except Exception as err:
        # A 200 that is not a completion: a base URL without /v1, a web page.
        print(f"  ✗ 200 that is no completion ({raw.headers.get('content-type', '?')}):"
              f" {type(err).__name__}: {err}")
        print(f"    body: {raw.http_response.text[:300]!r}")
        return False
    try:
        answer = llm._loads(llm._content(resp))
        right = llm._ids(answer) == {0}
        verdict = f"JSON {json.dumps(answer, ensure_ascii=False)[:120]}" + (
            "" if right else " — not the answer asked for, ids [0]")
    except json.JSONDecodeError as err:
        right, verdict = False, f"no JSON ({err.msg})"
    tokens = getattr(resp.usage, "total_tokens", None) if resp.usage else None
    print(f"  {'✓' if right else '✗'} {seconds:.1f}s · {verdict}")
    print(f"    answered by {resp.model or '?'} · tokens {tokens if tokens is not None else '?'}"
          f"{' · thinks out loud first' if '<think>' in text else ''}")
    print(f"    {limits(raw.headers)}")
    if not right:
        print(f"    raw: {text[:300]!r}")
    return right


async def burst(one: config.Link, n: int) -> None:
    api = client(cfg.providers[one.provider])
    started = time.monotonic()
    results = await asyncio.gather(*(ask(api, one.model, json_mode=True) for _ in range(n)))
    took = time.monotonic() - started
    outcome: Counter[str] = Counter()
    first_429 = None
    for _, raw, exc in results:
        if exc is None:
            outcome["200"] += 1
        elif isinstance(exc, openai.APIStatusError):
            outcome[str(exc.status_code)] += 1
            if exc.status_code == 429 and first_429 is None:
                first_429 = exc
        else:
            outcome[type(exc).__name__] += 1
    print(f"  burst of {n} in {took:.1f}s: "
          + ", ".join(f"{k} ×{v}" for k, v in sorted(outcome.items())))
    if first_429 is not None:
        print("  the first 429:")
        report_error(first_429)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("models", nargs="*",
                        help="provider:model words, as MODEL_* spells them (default: every chain)")
    parser.add_argument("--burst", type=int, default=0,
                        help="also send this many requests at once to each model")
    args = parser.parse_args()
    specs = args.models or [spec for _, spec in config.chains()]
    links = list(dict.fromkeys(one for spec in specs for one in config.links(spec)))
    if not links:
        print("no models to try: set MODEL_* or name them")
        return 2
    print("MODEL_* as configured:")
    for name, spec in config.chains():
        print(f"  {name} = {spec}")
    print()

    async with aiohttp.ClientSession() as session:
        catalogs = {}
        for name in dict.fromkeys(one.provider for one in links):
            catalogs[name] = await listed(session, cfg.providers[name])

    failed = 0
    for one in links:
        provider = cfg.providers[one.provider]
        print(f"== {one}  ({provider.shown_url}, timeout {provider.timeout:g}s)")
        ok = True
        catalog = catalogs.get(one.provider)
        if catalog is not None:
            print(f"  listed by the provider: {'yes' if one.model in catalog else 'NO'}")
            ok = one.model in catalog
        if not provider.api_key:
            print(f"  {provider.env}_API_KEY is not set: only the catalog was checked")
            ok = False
        else:
            ok = await once(one) and ok
            if args.burst:
                await burst(one, args.burst)
        failed += not ok
        print()
    print(f"{len(links) - failed} of {len(links)} model(s) answered as asked")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
