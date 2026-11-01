"""Configuration, entirely from environment variables.

Only what the core needs lives here. Anything a single platform cares about —
Telegram's API credentials, Reddit's User-Agent — belongs to the adapter that reads
it, so a deployment that runs one source never has to invent values for
another. `req`, `ids` and `words` are shared with the adapters for that.
"""

import contextlib
import os
import re
from typing import NamedTuple
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def req(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        raise SystemExit(f"missing required env var: {name}")
    return v


def words(name: str, default: str = "") -> list[str]:
    """Space- or comma-separated list, in the order written."""
    return [x for x in os.environ.get(name, default).replace(",", " ").split() if x]


def ids(name: str) -> set[int]:
    return {int(x) for x in words(name)}


# --- LLM providers ------------------------------------------------------------
# A provider is an OpenAI-compatible endpoint: <NAME>_BASE_URL, <NAME>_API_KEY
# and <NAME>_TIMEOUT. Any name works once both its BASE_URL and its API_KEY are
# set — both, so a stray ANTHROPIC_BASE_URL some other tool exported does not
# turn `anthropic:` into a provider; these two have their URLs built in, so a
# key is all they need. `llm` is the provider this used
# to be the only one of — LLM_BASE_URL, LLM_API_KEY — and a model named
# without a provider in front still goes there.
DEFAULT_PROVIDER = "llm"
PROVIDER_URLS = {
    "nim": "https://integrate.api.nvidia.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}
# A free provider that hangs must not hold a post for the two minutes the paid
# one behind it gets: NIM gives up sooner, and the next model in line takes it.
PROVIDER_TIMEOUTS = {"nim": 40.0}
_PROVIDER_NAME = re.compile(r"[a-z][a-z0-9_]*")


class Provider(NamedTuple):
    name: str
    base_url: str
    api_key: str
    timeout: float

    @property
    def env(self) -> str:
        """The prefix of its variables, for messages that tell what to set."""
        return self.name.upper()

    @property
    def shown_url(self) -> str:
        """base_url fit for a chat that outlives it: no password or token in
        the userinfo or the query, which some gateways take their key in."""
        parts = urlsplit(self.base_url)
        if not parts.hostname:
            return self.base_url
        with contextlib.suppress(ValueError):  # a port that is not a number
            if parts.port:
                return urlunsplit((parts.scheme, f"{parts.hostname}:{parts.port}", parts.path, "", ""))
        return urlunsplit((parts.scheme, parts.hostname, parts.path, "", ""))


def _providers() -> dict[str, Provider]:
    names = {DEFAULT_PROVIDER, *PROVIDER_URLS}
    names |= {
        name for key in os.environ if key.endswith("_BASE_URL")
        and _PROVIDER_NAME.fullmatch(name := key[: -len("_BASE_URL")].lower())
        and os.environ[key] and os.environ.get(f"{name.upper()}_API_KEY")
    }
    default_timeout = float(os.environ.get("LLM_TIMEOUT", "120"))
    out = {}
    for name in names:
        env = name.upper()
        url = os.environ.get(f"{env}_BASE_URL") or PROVIDER_URLS.get(name, "")
        if name == DEFAULT_PROVIDER:
            url = url or "https://api.openai.com/v1"
        timeout = os.environ.get(f"{env}_TIMEOUT") or PROVIDER_TIMEOUTS.get(name, default_timeout)
        try:
            timeout = float(timeout)
        except ValueError:
            raise SystemExit(f"{env}_TIMEOUT is seconds, got {timeout!r}") from None
        out[name] = Provider(name, url, os.environ.get(f"{env}_API_KEY", ""), timeout)
    return out


class Link(NamedTuple):
    """One model on one provider: a link in a role's chain."""

    provider: str
    model: str

    def __str__(self) -> str:
        # Spelled the way MODEL_* spells it, so the log, the alerts and
        # /status name a model exactly as the .env does — and read back as
        # the same link: a bare model that starts like a provider keeps its
        # `llm:` in front.
        if self.provider != DEFAULT_PROVIDER:
            return f"{self.provider}:{self.model}"
        head, sep, _ = self.model.partition(":")
        return f"{DEFAULT_PROVIDER}:{self.model}" if sep and head.lower() in cfg.providers else self.model


def link(word: str) -> Link:
    """`provider:model`, or a bare model on the default provider.

    Only a provider the configuration knows counts as a prefix: model names
    carry colons of their own (`qwen/qwen3.8-27b:free`), and a bare one of those
    is a model on LLM_BASE_URL, as it always was.
    """
    name, sep, model = word.partition(":")
    if sep and name.lower() in cfg.providers:
        return Link(name.lower(), model)
    return Link(DEFAULT_PROVIDER, word)


def links(spec: str) -> tuple[Link, ...]:
    """A MODEL_* value: its links, most preferred first. The last one is the
    reserve — the stable model the rest fall back to."""
    return tuple(link(w) for w in spec.replace(",", " ").split())


TIERS = ("a", "b")
DEFAULT_SCORE_TIERS = "a b"
DEFAULT_REPLY_TIERS = "a"
SCORE_LEVELS = range(1, 6)
DEFAULT_SCORE_MIN = "4"
# On and off, for a setting that is on unless it says otherwise: anything else
# stops the start rather than quietly reading as one of the two.
_ON, _OFF = ("1", "true", "yes", "on"), ("", "0", "false", "no", "off")


def _score_min(raw: str) -> int:
    """SCORE_MIN as a level, or 0 when it is not one — validate() says so."""
    raw = raw.strip()
    return int(raw) if raw.isascii() and raw.isdigit() and int(raw) in SCORE_LEVELS else 0


class Config:
    # --- which sources run ---
    # One name per adapter package under tgparser/sources/. Telegram alone by
    # default, so an existing deployment upgrades without touching its .env.
    sources = words("SOURCES", "telegram")

    # --- LLM (OpenAI-compatible, provider-agnostic) ---
    llm_base_url = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
    llm_api_key = os.environ.get("LLM_API_KEY", "")
    # Every provider there is a BASE_URL for, and the built-in ones.
    providers = _providers()
    # Each model below is a chain: `provider:model` words, most preferred
    # first, and the last one is the reserve. A call goes to the first one that
    # is up; one that is down or rate-limited is skipped until it answers
    # again. A single bare name is one model on LLM_BASE_URL, as it always was.
    model_cheap = os.environ.get("MODEL_CHEAP") or "gpt-4o-mini"
    model_smart = os.environ.get("MODEL_SMART") or "gpt-4o"
    # Drafting a reply is a writing task, not a judgement call — the smart model
    # by default, but worth pointing at a cheaper one if the bill says so.
    model_reply = os.environ.get("MODEL_REPLY") or model_smart
    # A dead provider (expired key, expired subscription, endpoint down) looks
    # exactly like a run of failed requests. Tell the admins instead of filling
    # the log for hours, and keep reminding them while it stays down.
    llm_alert_after = int(os.environ.get("LLM_ALERT_AFTER", "3"))
    llm_alert_every = float(os.environ.get("LLM_ALERT_EVERY", "1800"))
    # How long a chain may run on its reserve alone — every model in front of
    # it down — before the admins hear that the free ones are gone and the
    # paid one is being billed. Once per such stretch, and once when it ends.
    llm_fallback_alert_after = float(os.environ.get("LLM_FALLBACK_ALERT_AFTER", "1800"))
    # A router alias serves a different model per call, and some of them
    # cannot answer in JSON at all — retrying is what lands on one that
    # can. See core.llm._json_call for why that beats the fallback.
    llm_json_attempts = max(1, int(os.environ.get("LLM_JSON_ATTEMPTS", "3")))
    # While the provider is down — a rate limit, no credits, a dead key, an
    # outage — calls wait for it instead of failing, and the posts wait with
    # them (see core.llm._request). The next try comes LLM_RETRY_MIN seconds
    # later, doubling up to LLM_RETRY_MAX. A limit that names its reset is
    # waited out to that moment, but asked again at least every LLM_RETRY_MAX,
    # so credits bought mid-way are picked up within minutes, not at midnight.
    llm_retry_min = max(1.0, float(os.environ.get("LLM_RETRY_MIN", "15")))
    llm_retry_max = max(llm_retry_min, float(os.environ.get("LLM_RETRY_MAX", "600")))
    # Seconds one request may take. The SDK's own default is ten minutes, and it
    # used to retry twice more on its own (core.llm.client turns that off), so a
    # hung call held a post for half an hour before anything here saw it. The
    # default for every provider; <NAME>_TIMEOUT sets one of them apart.
    llm_timeout = float(os.environ.get("LLM_TIMEOUT", "120"))
    # The score, the vacancy check and the draft wait a set time for the whole
    # chain (SCORE_TIMEOUT, REPLY_TIMEOUT). A model of it that has not answered
    # in this many seconds is left to go on, and the next one is asked as well:
    # the first answer wins (see core.llm._race). 0 asks one model at a time.
    llm_hedge_after = max(0.0, float(os.environ.get("LLM_HEDGE_AFTER", "5")))

    # --- Behaviour knobs ---
    db_path = os.environ.get("DB_PATH", "tgparser.db")
    context_size = int(os.environ.get("CONTEXT_SIZE", "6"))
    classify_batch = int(os.environ.get("CLASSIFY_BATCH", "20"))
    classify_wait = float(os.environ.get("CLASSIFY_WAIT", "8"))
    # A day, not half an hour: the repost that matters is the one where a client
    # deletes the message and posts it again hours later, or bumps it the next
    # morning. Orders are kept at least this long (see store.prune_seen).
    dedup_window = int(os.environ.get("DEDUP_WINDOW", "86400"))
    dedup_ratio = float(os.environ.get("DEDUP_RATIO", "0.72"))
    # Same client, reposted: the usual case, and the one where the wording moves
    # most, so it gets a lower bar than a copy-paste between two strangers' chats.
    dedup_ratio_client = float(os.environ.get("DEDUP_RATIO_CLIENT", "0.6"))
    # Share of one order's words the other has to contain before the expensive
    # character match is worth running. Low on purpose: it is there to throw out
    # the obviously unrelated, not to decide anything. Real reposts measure 0.5
    # and up, unrelated orders 0.3 and down.
    dedup_overlap = float(os.environ.get("DEDUP_OVERLAP", "0.34"))
    # Ceiling on the fuzzy scan, so a busy day cannot turn dedup into the slow
    # part of the loop. Newest orders are compared first.
    dedup_scan = int(os.environ.get("DEDUP_SCAN", "600"))
    # Days each post's journal row is kept: its text, what every stage made of
    # it and which model said so, whatever the outcome (see store.journal).
    # Twice the week a claim is kept, so a week's posts can be read back against
    # the week before. 0 keeps no journal at all.
    journal_days = int(os.environ.get("JOURNAL_DAYS", "14"))

    # --- what stage 2's verdicts mean ---
    # Reasons that mean "not work we take": dropped outright, never delivered.
    # Not `vacancy`: a staff role in IT goes to the topics bound with
    # /bind vacancies, where the team offers to do the job as a contractor.
    # Add it back to drop vacancies as before. Validated against
    # llm.REJECT_REASONS at import of that module, which is where the list
    # itself lives.
    drop_reasons = frozenset(words("DROP_REASONS", "not_dev ad self_promo digest no_task"))

    # --- auto-drafted replies ---
    # Which tiers get a ready-to-send first message to the client. Empty turns
    # the feature off entirely; 'a b' drafts for doubtful cards too.
    reply_tiers = frozenset(x.lower() for x in words("REPLY_TIERS", DEFAULT_REPLY_TIERS)
                            if x.lower() in TIERS)
    reply_timeout = float(os.environ.get("REPLY_TIMEOUT", "45"))
    reply_max_chars = int(os.environ.get("REPLY_MAX_CHARS", "1200"))

    # --- stage 3: how well a new order fits the team, 1..5 ---
    # Which tiers get a score. Both, out of the box: doubtful cards are the ones
    # read by hand, so the ones a score saves the most time on. 'a' scores clean
    # orders only; empty turns it off. Anything else stops the start (validate).
    score_tiers = frozenset(x.lower() for x in words("SCORE_TIERS", DEFAULT_SCORE_TIERS)
                            if x.lower() in TIERS)
    # A judgement against the profile, not a writing task: the smart model.
    model_score = os.environ.get("MODEL_SCORE") or model_smart
    score_timeout = float(os.environ.get("SCORE_TIMEOUT", "30"))
    # The lowest score whose card is delivered. Four out of the box: a 5 alone
    # kept out every order that names no budget, and those are most of the ones
    # worth answering. Anything under it is stored, counted `hidden` and sent
    # nowhere. 1 delivers every card, as before there was a minimum. An order
    # the score could not be had for goes to private chats only (llm.judged).
    score_min = _score_min(os.environ.get("SCORE_MIN", DEFAULT_SCORE_MIN))
    # Each new staff vacancy is checked against the profile on MODEL_SCORE
    # before its card goes out: remote only, our stack, open to Ukraine and
    # Czechia. On unless this says 0; one that fails is stored, counted
    # `hidden` and sent nowhere.
    vacancy_check = os.environ.get("VACANCY_CHECK", "1").strip().lower() not in _OFF
    # team.md and portfolio.md. Relative to the working directory, which the
    # systemd unit sets to the checkout.
    profile_dir = os.environ.get("PROFILE_DIR", "profile")

    # --- daily recap (direct messages only, never groups) ---
    recap_hour = int(os.environ.get("RECAP_HOUR", "10"))
    recap_tz = os.environ.get("RECAP_TZ", "Europe/Moscow")

    # Shadow mode: run the whole pipeline but log notifications instead of
    # sending them. Everything upstream of delivery is exercised for real.
    dry_run = os.environ.get("DRY_RUN", "") not in ("", "0", "false")


cfg = Config()

_tz: ZoneInfo | None = None


def tz() -> ZoneInfo:
    """Timezone the daily buckets and the recap clock are expressed in."""
    global _tz
    if _tz is None:
        try:
            _tz = ZoneInfo(cfg.recap_tz)
        except ZoneInfoNotFoundError as exc:
            # Either a typo, or a stripped-down image with no /usr/share/zoneinfo.
            raise SystemExit(
                f"RECAP_TZ {cfg.recap_tz!r} not found: {exc}. Check the spelling,"
                " or install the system tzdata package (`uv add tzdata` also works)."
            ) from exc
        except ValueError as exc:
            raise SystemExit(f"bad RECAP_TZ {cfg.recap_tz!r}: {exc}") from exc
    return _tz


def chains() -> list[tuple[str, str]]:
    """(variable, chain) for every role that runs: the two stages always, the
    score and the draft only when some tier gets them — the score's chain also
    when vacancies are checked, which runs on it."""
    out = [("MODEL_CHEAP", cfg.model_cheap), ("MODEL_SMART", cfg.model_smart)]
    if cfg.score_tiers or cfg.vacancy_check:
        out.append(("MODEL_SCORE", cfg.model_score))
    if cfg.reply_tiers:
        out.append(("MODEL_REPLY", cfg.model_reply))
    return out


def _undeclared(one: Link) -> str | None:
    """The provider a word on the default provider was surely meant for, if
    it names one that does not exist: `groq:` with only half of GROQ_BASE_URL
    and GROQ_API_KEY set, or a typo like `nmi:org/model`. Such a word would go
    to LLM_BASE_URL as a model name and fail there on every call. A model's own
    colon passes: `org/model:free` has a slash in front of it, a local tag like
    `llama3:8b` has none after it, and `llm:nim:x` asked for this on purpose."""
    prefix, sep, rest = one.model.partition(":")
    if (one.provider != DEFAULT_PROVIDER or not sep or prefix.lower() in cfg.providers
            or not _PROVIDER_NAME.fullmatch(prefix.lower())):
        return None
    env = prefix.upper()
    if "/" in rest or any(f"{env}_{what}" in os.environ for what in ("BASE_URL", "API_KEY", "TIMEOUT")):
        return prefix.lower()
    return None


def _check_chain(name: str, spec: str) -> None:
    chain = links(spec)
    if not chain:
        raise SystemExit(f"{name} is empty: no model to ask")
    for i, one in enumerate(chain):
        if not one.model:
            raise SystemExit(f"{name}: no model after {one.provider}:")
        if one in chain[:i]:
            raise SystemExit(f"{name} names {one} twice")
        if (meant := _undeclared(one)) is not None:
            raise SystemExit(
                f"{name}: {meant!r} in {one} is no provider — there are"
                f" {', '.join(sorted(cfg.providers))}. A typo, or a new one that needs both"
                f" {meant.upper()}_BASE_URL and {meant.upper()}_API_KEY"
            )
        provider = cfg.providers[one.provider]
        if not provider.api_key:
            raise SystemExit(
                f"{provider.env}_API_KEY is not set, and {name} sends {one} to"
                f" {provider.shown_url}"
            )


def validate() -> None:
    """Fail fast at startup rather than at first use.

    Only the neutral half. Every enabled source, and the delivery channel,
    validate their own environment — see registry.load and __main__.
    """
    for name, spec in chains():
        _check_chain(name, spec)
    if not cfg.sources:
        raise SystemExit("SOURCES is empty: nothing would be read")
    if not 0 <= cfg.recap_hour <= 23:
        raise SystemExit(f"RECAP_HOUR must be 0-23, got {cfg.recap_hour}")
    if cfg.journal_days < 0:
        raise SystemExit(f"JOURNAL_DAYS is a number of days, 0 for none; got {cfg.journal_days}")
    # Scoring is on unless this says otherwise, so a value it cannot read —
    # `true`, `1`, `yes` — must not quietly read as "off".
    if bad := [x for x in words("SCORE_TIERS", DEFAULT_SCORE_TIERS) if x.lower() not in TIERS]:
        raise SystemExit(
            f"SCORE_TIERS takes the tiers to score, 'a' and/or 'b', or nothing to"
            f" turn scoring off; got {' '.join(bad)!r}"
        )
    if not _score_min(raw := os.environ.get("SCORE_MIN", DEFAULT_SCORE_MIN)):
        raise SystemExit(f"SCORE_MIN is the lowest score a card is delivered with, 1 to 5;"
                         f" got {raw!r}")
    if (raw := os.environ.get("VACANCY_CHECK", "1").strip().lower()) not in _ON + _OFF:
        raise SystemExit(f"VACANCY_CHECK is 1 to check vacancies before their card goes out,"
                         f" 0 to send them unchecked; got {raw!r}")
    # Same for the drafts: `true` or `A B` used to read as no drafts at all.
    if bad := [x for x in words("REPLY_TIERS", DEFAULT_REPLY_TIERS) if x.lower() not in TIERS]:
        raise SystemExit(
            f"REPLY_TIERS takes the tiers to draft a reply for, 'a' and/or 'b', or"
            f" nothing to turn drafts off; got {' '.join(bad)!r}"
        )
    tz()
