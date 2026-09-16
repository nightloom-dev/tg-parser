"""Configuration, entirely from environment variables."""

import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _req(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        raise SystemExit(f"missing required env var: {name}")
    return v


def _ids(name: str) -> set[int]:
    raw = os.environ.get(name, "")
    return {int(x) for x in raw.replace(",", " ").split() if x.strip()}


class Config:
    # --- Telegram user account (reader) ---
    api_id = int(_req("TG_API_ID")) if os.environ.get("TG_API_ID") else 0
    api_hash = os.environ.get("TG_API_HASH", "")
    # Generated once locally with scripts/login.py; VPS never sees a phone prompt.
    session = os.environ.get("TG_SESSION", "")

    # --- Telegram bot (delivery) ---
    bot_token = os.environ.get("BOT_TOKEN", "")
    # Only these user ids may run /add, /remove, /bind, /unbind.
    admins = _ids("ADMIN_IDS")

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

    # --- Behaviour knobs ---
    db_path = os.environ.get("DB_PATH", "tgparser.db")
    context_size = int(os.environ.get("CONTEXT_SIZE", "6"))
    poll_interval = int(os.environ.get("POLL_INTERVAL", "75"))
    sweep_interval = int(os.environ.get("SWEEP_INTERVAL", "180"))
    classify_batch = int(os.environ.get("CLASSIFY_BATCH", "20"))
    classify_wait = float(os.environ.get("CLASSIFY_WAIT", "8"))
    # A day, not half an hour: the repost that matters is the one where a client
    # deletes the message and posts it again hours later, or bumps it the next
    # morning. Orders are kept at least this long (see db.prune_seen).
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

    # --- auto-drafted replies ---
    # Which tiers get a ready-to-send first message to the client. Empty turns
    # the feature off entirely; 'a b' drafts for doubtful cards too.
    reply_tiers = frozenset(
        x for x in os.environ.get("REPLY_TIERS", "a").replace(",", " ").split() if x in ("a", "b")
    )
    reply_timeout = float(os.environ.get("REPLY_TIMEOUT", "45"))
    reply_max_chars = int(os.environ.get("REPLY_MAX_CHARS", "1200"))

    # --- daily recap (direct messages only, never groups) ---
    recap_hour = int(os.environ.get("RECAP_HOUR", "10"))
    recap_tz = os.environ.get("RECAP_TZ", "Europe/Moscow")

    # Mass-joining in a short window is the classic spam signature. Sources that
    # are publicly readable never count against this — they are not joined.
    max_joins_per_day = int(os.environ.get("MAX_JOINS_PER_DAY", "3"))

    # Shadow mode: run the whole pipeline but log notifications instead of
    # sending them. Everything upstream of Telegram is exercised for real.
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
    """Fail fast at startup rather than at first use."""
    for name in ("TG_API_ID", "TG_API_HASH", "TG_SESSION", "BOT_TOKEN", "LLM_API_KEY"):
        _req(name)
    if not cfg.admins:
        raise SystemExit("ADMIN_IDS is empty: nobody could manage the bot")
    if not 0 <= cfg.recap_hour <= 23:
        raise SystemExit(f"RECAP_HOUR must be 0-23, got {cfg.recap_hour}")
    tz()
