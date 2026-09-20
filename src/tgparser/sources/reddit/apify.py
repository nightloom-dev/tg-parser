"""The bit of Apify's REST API this project needs: run an actor, take its rows.

Apify is used instead of Reddit's own API because it needs no Reddit app, no
OAuth refresh and no per-account rate budget — one HTTP call returns the parsed
listing. What it does have is a queue: an actor run can be throttled, can take
minutes, and can fail for reasons that clear on their own, so everything here
is about telling those apart from the ones that never will.
"""

import asyncio
import logging

import aiohttp

log = logging.getLogger(__name__)

API_BASE = "https://api.apify.com/v2"
# Apify's own ceiling on a synchronous run. Asking for more is rejected.
MAX_RUN_SECONDS = 300.0

# Backoff between attempts at a call that failed for a reason that might clear.
RETRY_BASE = 5.0
RETRY_MAX = 120.0


class ApifyError(RuntimeError):
    """The call failed. Transient unless it is an ApifyFatal."""


class ApifyFatal(ApifyError):
    """A wrong token, a missing actor, an input the actor refuses.

    Retrying cannot fix any of these, so the caller is told to stop rather than
    spend the next hour asking the same question.
    """


class Apify:
    """One actor, called over and over. Owns its HTTP session."""

    def __init__(
        self,
        token: str,
        actor_id: str,
        *,
        run_timeout: float = 180.0,
        retries: int = 3,
    ) -> None:
        self._token = token
        # Apify writes actor ids as `user~actor` in a URL path; a copy-pasted
        # `user/actor` means the same thing and is the easier mistake to make.
        self._actor = actor_id.strip().replace("/", "~")
        self._run_timeout = min(max(run_timeout, 10.0), MAX_RUN_SECONDS)
        self._retries = max(0, retries)
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "Apify":
        # A little past the run's own ceiling: the server is supposed to answer
        # with whatever it has when the run times out, and that answer is worth
        # waiting for.
        timeout = aiohttp.ClientTimeout(total=self._run_timeout + 30)
        self._session = aiohttp.ClientSession(
            timeout=timeout, headers={"Authorization": f"Bearer {self._token}"}
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def dataset_items(self, actor_input: dict) -> list[dict]:
        """Run the actor to completion and return its dataset, with retries."""
        delay = RETRY_BASE
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                rows = await self._attempt(actor_input)
            except ApifyFatal:
                raise
            except ApifyError as exc:
                last = exc
                wait = getattr(exc, "retry_after", None) or delay
                if attempt == self._retries:
                    break
                log.warning(
                    "apify: %s — retrying in %.0fs (%d/%d)",
                    exc, wait, attempt + 1, self._retries,
                )
                await asyncio.sleep(wait)
                delay = min(delay * 2, RETRY_MAX)
            else:
                # Scrapers occasionally emit a bare string or a null between the
                # rows. Dropping them here keeps every caller from re-checking.
                return [row for row in rows if isinstance(row, dict)]
        raise ApifyError(f"apify: giving up after {self._retries + 1} attempts: {last}")

    async def _attempt(self, actor_input: dict) -> list[dict]:
        if self._session is None:
            raise RuntimeError("use Apify as an async context manager")
        url = f"{API_BASE}/acts/{self._actor}/run-sync-get-dataset-items"
        params = {"timeout": str(int(self._run_timeout)), "clean": "true"}
        try:
            async with self._session.post(url, params=params, json=actor_input) as resp:
                body = await resp.text()
                self._raise_for_status(resp, body)
                data = await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
            # A dropped connection, a run that outlived the ceiling, or a body
            # that is not the JSON it claims to be — an HTML error page from a
            # proxy, or a transfer cut short. ValueError covers both
            # JSONDecodeError and UnicodeDecodeError. All are worth another go,
            # and none of them should reach the supervisor as a fatal.
            raise ApifyError(f"{type(exc).__name__}: {exc}") from exc
        if isinstance(data, dict):
            # The endpoint answers with an object only to report a problem.
            raise ApifyError(f"unexpected object response: {str(data)[:300]}")
        if not isinstance(data, list):
            raise ApifyError(f"unexpected response type {type(data).__name__}")
        return data

    @staticmethod
    def _raise_for_status(resp: aiohttp.ClientResponse, body: str) -> None:
        if resp.status < 400:
            return
        detail = body.strip()[:300]
        # 408 and 409 say "the same request, later" as much as 429 does; every
        # other 4xx means the token, the actor or the input, which no amount of
        # waiting fixes.
        if resp.status in (408, 409, 429) or resp.status >= 500:
            exc = ApifyError(f"HTTP {resp.status}: {detail}")
            # Apify sets Retry-After when it means it; honour it over our own
            # backoff, which knows nothing about the queue on the other side.
            raw = resp.headers.get("Retry-After", "")
            try:
                exc.retry_after = min(float(raw), RETRY_MAX)  # type: ignore[attr-defined]
            except ValueError:
                pass
            raise exc
        raise ApifyFatal(f"HTTP {resp.status}: {detail}")
