"""Configuration, entirely from environment variables.

Only what the core needs lives here. Anything a single platform cares about —
Telegram's API credentials, Reddit's User-Agent — belongs to the adapter that reads
it, so a deployment that runs one source never has to invent values for
another. `req`, `ids` and `words` are shared with the adapters for that.
"""

import os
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


# Kept private to this module; adapters use `req`/`words`/`ids` above.
_req = req

TIERS = ("a", "b")
DEFAULT_SCORE_TIERS = "a b"
DEFAULT_REPLY_TIERS = "a"


class Config:
    # --- which sources run ---
    # One name per adapter package under tgparser/sources/. Telegram alone by
    # default, so an existing deployment upgrades without touching its .env.
    sources = words("SOURCES", "telegram")

    # --- LLM (OpenAI-compatible, provider-agnostic) ---
    llm_base_url = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
    llm_api_key = os.environ.get("LLM_API_KEY", "")
    model_cheap = os.environ.get("MODEL_CHEAP", "gpt-4o-mini")
    model_smart = os.environ.get("MODEL_SMART", "gpt-4o")
    # Drafting a reply is a writing task, not a judgement call — the smart model
    # by default, but worth pointing at a cheaper one if the bill says so.
    model_reply = os.environ.get("MODEL_REPLY") or model_smart
    # A dead provider (expired key, expired subscription, endpoint down) looks
    # exactly like a run of failed requests. Tell the admins instead of filling
    # the log for hours, and keep reminding them while it stays down.
    llm_alert_after = int(os.environ.get("LLM_ALERT_AFTER", "3"))
    llm_alert_every = float(os.environ.get("LLM_ALERT_EVERY", "1800"))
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
    # hung call held a post for half an hour before anything here saw it.
    llm_timeout = float(os.environ.get("LLM_TIMEOUT", "120"))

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

    # --- what stage 2's verdicts mean ---
    # Reasons that mean "not IT work for hire at all": dropped outright, never
    # delivered. `vacancy` stays deliverable — an in-house dev role is still IT,
    # and the operator decides. Validated against llm.REJECT_REASONS at import
    # of that module, which is where the list itself lives.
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


def validate() -> None:
    """Fail fast at startup rather than at first use.

    Only the neutral half. Every enabled source, and the delivery channel,
    validate their own environment — see registry.load and __main__.
    """
    _req("LLM_API_KEY")
    if not cfg.sources:
        raise SystemExit("SOURCES is empty: nothing would be read")
    if not 0 <= cfg.recap_hour <= 23:
        raise SystemExit(f"RECAP_HOUR must be 0-23, got {cfg.recap_hour}")
    # Scoring is on unless this says otherwise, so a value it cannot read —
    # `true`, `1`, `yes` — must not quietly read as "off".
    if bad := [x for x in words("SCORE_TIERS", DEFAULT_SCORE_TIERS) if x.lower() not in TIERS]:
        raise SystemExit(
            f"SCORE_TIERS takes the tiers to score, 'a' and/or 'b', or nothing to"
            f" turn scoring off; got {' '.join(bad)!r}"
        )
    # Same for the drafts: `true` or `A B` used to read as no drafts at all.
    if bad := [x for x in words("REPLY_TIERS", DEFAULT_REPLY_TIERS) if x.lower() not in TIERS]:
        raise SystemExit(
            f"REPLY_TIERS takes the tiers to draft a reply for, 'a' and/or 'b', or"
            f" nothing to turn drafts off; got {' '.join(bad)!r}"
        )
    tz()
