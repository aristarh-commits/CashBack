"""HTTP client to the Recommendation API with retry + circuit breaker."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

log = structlog.get_logger("mobile.recommendation_client")


class CircuitBreakerOpen(Exception):
    """Raised when the breaker is open and we refuse to call upstream."""


class UpstreamClientError(Exception):
    """Upstream answered 4xx: the request is at fault, not the service.

    Not retried and not a breaker failure (B30): a 404 for one new client
    used to be retried and counted, so five such clients opened the breaker
    for everyone for 30 s."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


# Повторять можно только то, что апстрим точно не выполнил: GET
# /recommendations не идемпотентен — занимает слоты R3/R4 и пишет строки
# показа. Повтор после 500 или тайм-аута чтения тратил бы второй набор
# офферов, а клиент первого не увидел бы. 503 rec_api отдаёт до записи
# («модель не загружена»); 408/429 — перегрузка, а не ошибка запроса.
_NOT_PROCESSED = frozenset({408, 429, 503})
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class CircuitBreaker:
    """Tiny circuit breaker (closed / open / half-open).

    * counts consecutive failures
    * opens after ``failure_threshold`` failures
    * stays open for ``reset_seconds``, then admits a single probe call
    """

    def __init__(self, failure_threshold: int = 5, reset_seconds: int = 30) -> None:
        self._threshold = failure_threshold
        self._reset = reset_seconds
        self._failures = 0
        self._opened_at: float | None = None
        self._probing = False
        self._lock = asyncio.Lock()

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if time.monotonic() - self._opened_at >= self._reset:
            return "half_open"
        return "open"

    async def before_call(self) -> bool:
        """Admit the call; ``True`` — it is the half-open probe."""
        async with self._lock:
            state = self.state
            if state == "open":
                raise CircuitBreakerOpen(
                    f"breaker open ({self._failures} failures); retry in "
                    f"{int(self._reset - (time.monotonic() - (self._opened_at or 0)))}s"
                )
            if state == "half_open":
                if self._probing:
                    raise CircuitBreakerOpen("breaker half-open, probe in progress")
                self._probing = True
                return True
            return False

    async def record_success(self) -> None:
        async with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probing = False

    async def record_failure(self) -> None:
        async with self._lock:
            self._failures += 1
            # Неудачная проба снова открывает breaker на весь reset_seconds;
            # раньше он навсегда оставался half-open и пропускал всех.
            if self._failures >= self._threshold and self.state != "open":
                self._opened_at = time.monotonic()
                log.warning("circuit_breaker_opened", failures=self._failures)
            self._probing = False

    def abandon_probe(self) -> None:
        """The probe ended without a verdict (cancelled) — let another try."""
        self._probing = False


# ---------------------------------------------------------------------------
class RecommendationClient:
    """Calls the Recommendation API behind a circuit breaker.

    5xx, 408/429 and network errors count as breaker failures, but only the
    ones where the request was not processed (``_NOT_PROCESSED``,
    ``_NOT_SENT``) are retried. Any other 4xx is raised as
    :class:`UpstreamClientError` at once and leaves a closed breaker as it
    was — the service answered, it is alive."""

    def __init__(
        self,
        base_url: str,
        http_client: httpx.AsyncClient,
        *,
        breaker: CircuitBreaker | None = None,
        max_attempts: int = 3,
        auth_header_provider: Callable[[], dict] | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._http = http_client
        self._breaker = breaker or CircuitBreaker()
        self._max_attempts = max_attempts
        # Провайдер service-токена (beyond-plan): Bearer на каждый вызов.
        self._auth = auth_header_provider

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    # ------------------------------------------------------------------
    async def _call(self, fn: Callable[[], Awaitable[httpx.Response]]) -> dict:
        probe = await self._breaker.before_call()
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_attempts),
                wait=wait_exponential_jitter(initial=0.1, max=2.0),
                retry=retry_if_exception_type((*_NOT_SENT, _RetryableUpstream)),
                reraise=True,
            ):
                with attempt:
                    response = await fn()
                    code = response.status_code
                    where = f"{response.request.method} {response.request.url} " f"-> {code}"
                    if code in _NOT_PROCESSED:
                        raise _RetryableUpstream(where)
                    if code >= 500:
                        raise UpstreamServerError(where)
                    if code >= 400:
                        raise UpstreamClientError(code, where)
                    response.raise_for_status()
                    await self._breaker.record_success()
                    return response.json()
            raise AssertionError("unreachable: reraise=True")
        except UpstreamClientError:
            if probe:
                await self._breaker.record_success()
            raise
        except Exception:
            await self._breaker.record_failure()
            raise
        except BaseException:  # отмена запроса: пробу не засчитываем
            if probe:
                self._breaker.abandon_probe()
            raise

    # ------------------------------------------------------------------
    async def get_recommendations(
        self,
        user_id: str,
        *,
        top_k: int = 5,
        limit: int | None = None,
        transaction_amount: float | None = None,
        channel: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {"top_k": top_k}
        if limit is not None:
            params["limit"] = limit
        if transaction_amount is not None:
            params["transaction_amount"] = transaction_amount
        if channel is not None:
            params["channel"] = channel

        headers = self._auth() if self._auth is not None else None

        async def _do() -> httpx.Response:
            return await self._http.get(
                f"{self._base}/recommendations/{user_id}",
                params=params,
                headers=headers,
                timeout=self._http.timeout,
            )

        return await self._call(_do)


class UpstreamServerError(Exception):
    """Upstream failed (5xx) and may have done part of the work: no retry."""


class _RetryableUpstream(UpstreamServerError):
    """Upstream refused before doing anything: safe to retry."""
