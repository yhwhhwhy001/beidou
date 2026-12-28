"""Async Binance USDⓈ-M REST client: HMAC signing, clock resync, retry/backoff, ambiguity semantics.

Ambiguity rule: a *read* that fails is retried; a *write* whose request was
sent but whose response is unknown (timeout after send, 5xx, the venue's own
backend timeout) raises :class:`OrderOutcomeUnknown` so the caller queries by
client id instead of re-submitting.  Deterministic venue rejections raise
:class:`VenueError`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import random
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import httpx

from beidou_exchange.guard import GuardError, MainnetRelease, WriteGuard, is_risk_reducing, normalize_host
from beidou_shared.http_retry import MAX_RETRY_BACKOFF_SECONDS, retry_after_seconds
from beidou_shared.network_evidence import NetworkAttempt
from beidou_shared.submission import bounded_read, monitoring_reads, read_deadline, submission_check
from beidou_shared.types import OrderOutcomeUnknown, VenueError

logger = logging.getLogger(__name__)

RETRYABLE_HTTP = frozenset({418, 429, 500, 502, 503, 504})
RETRYABLE_CODES = frozenset({-1003, -1015, -1021, -1001, -1008})
CLOCK_SKEW_CODE = -1021
# -1007 was in RETRYABLE_CODES until 2026-09-25, so a write that got it was signed again and re-sent.
# Binance's error-code page calls it a timeout waiting for the backend with the execution status
# UNKNOWN, and HTTP 408 is the status its general-info page gives that same timeout.  Re-sending does
# not bounce off the first order either: `newClientOrderId` only has to be unique among OPEN orders, and
# a MARKET order that filled is no longer open - so the retry was a second fill.  A read may still ask
# again; a write is `_ambiguous`.
BACKEND_TIMEOUT_HTTP = 408
BACKEND_TIMEOUT_CODE = -1007
# Keep a reserve for reconciliation and protection, independently of Retry-After.
USED_WEIGHT_WARN = 1_800
ENTRY_WEIGHT_LIMIT = 2_100
TRANSPORT_FAILURE_WARN = 3


class BinanceRestClient:
    def __init__(
        self,
        rest_url: str,
        api_key: str,
        api_secret: str,
        *,
        guard: WriteGuard | None = None,
        recv_window_ms: int = 10_000,
        timeout_seconds: float = 15.0,
        max_retries: int = 3,
        trust_env: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # An unguarded client may only use Demo/testnet. A guarded client must match its approved host.
        host = (urlsplit(rest_url).hostname or "").lower()
        if guard is None:
            normalize_host(rest_url.rstrip("/"))
        elif host != guard.host:
            raise GuardError(f"REST URL host {host!r} is not the host its guard approved ({guard.host!r})")
        self.rest_url = rest_url.rstrip("/")
        self.account_key_digest = hashlib.sha256(api_key.encode()).hexdigest()
        self._api_secret = api_secret.encode("utf-8")
        self._guard = guard
        self._recv_window = int(recv_window_ms)
        self._max_retries = max_retries
        self._trust_env = trust_env
        self.local_mock = type(transport) is httpx.MockTransport
        self._client = httpx.AsyncClient(
            base_url=self.rest_url,
            timeout=timeout_seconds,
            trust_env=trust_env,
            headers={"X-MBX-APIKEY": api_key, "User-Agent": "beidou-v5"},
            transport=transport,
        )
        self._monitor_client: httpx.AsyncClient | None = None
        self._injected_transport = transport
        self.clock_offset_ms = 0
        self.used_weight = 0
        self._minute_weight: int | None = None
        self._weight_minute = -1
        self._minute_peak = 0
        self.consecutive_transport_failures = 0
        self._weight_warned = False
        self._retry_not_before = 0.0

    def request_meter(self) -> tuple[int, int | None, bool]:
        """Exchange-adjusted time, current minute high water and active Retry-After."""
        now = self._timestamp_ms()
        used = self._minute_weight if self._weight_minute == now // 60000 else None
        return now, used, time.monotonic() < self._retry_not_before

    async def batch_entry_capacity(self, count: int) -> bool:
        """Refresh only absent or stale readings. Never retry around a valid quota refusal."""
        if (
            self._guard is not None
            and self._guard.mainnet is not None
            and (self._minute_weight is None or self._weight_minute != self._timestamp_ms() // 60000)
        ):
            try:
                async with asyncio.timeout(2):
                    result = await self.get("/fapi/v1/time")
                if not isinstance(result, dict) or type(result.get("serverTime")) is not int:
                    logger.warning("mainnet request reserve: invalid clock response")
                    return False
            except (TimeoutError, VenueError, httpx.TransportError, ValueError) as exc:
                logger.warning("mainnet request reserve: weight refresh failed (%s)", type(exc).__name__)
                return False
        return self.entry_capacity(count)

    def entry_capacity(self, count: int = 1) -> bool:
        # A shared IP may consume headroom between observations. Never skip a read to save weight.
        if self._guard is None or self._guard.mainnet is None:
            return True
        weight = self._minute_weight
        if weight is None or weight < 0:
            reason = "weight_unknown"
        elif self._weight_minute != self._timestamp_ms() // 60000:
            reason = "weight_stale"
        elif weight >= USED_WEIGHT_WARN:
            reason = "weight_high"
        elif weight + count * 100 > ENTRY_WEIGHT_LIMIT:
            reason = "reserve_exceeded"
        else:
            return True
        logger.warning("mainnet request reserve: %s weight=%s count=%d", reason, weight, count)
        return False

    @property
    def mainnet_release(self) -> MainnetRelease | None:
        return self._guard.mainnet if self._guard is not None else None

    async def aclose(self) -> None:
        try:
            if self._monitor_client is not None:
                await self._monitor_client.aclose()
        finally:
            await self._client.aclose()

    def _monitor_pool(self) -> httpx.AsyncClient:
        # Injected test transports own their connections. Never fall through to a live socket.
        if self._injected_transport is not None or self._client.is_closed:
            return self._client
        if self._monitor_client is None:
            self._monitor_client = httpx.AsyncClient(
                base_url=self.rest_url,
                headers=self._client.headers,
                trust_env=self._trust_env,
                timeout=self._client.timeout,
                limits=httpx.Limits(max_keepalive_connections=2, keepalive_expiry=90.0),
            )
        return self._monitor_client

    # --- clock ------------------------------------------------------------
    async def sync_clock(self) -> int:
        payload = await self.get("/fapi/v1/time")
        server = int(payload["serverTime"])
        self.clock_offset_ms = server - int(time.time() * 1000)
        return self.clock_offset_ms

    def _timestamp_ms(self) -> int:
        return int(time.time() * 1000) + self.clock_offset_ms

    def _sign(self, params: Mapping[str, Any]) -> dict[str, Any]:
        signed = {k: v for k, v in params.items() if v is not None}
        signed["timestamp"] = self._timestamp_ms()
        signed["recvWindow"] = self._recv_window
        query = urlencode(signed, doseq=True)
        signed["signature"] = hmac.new(self._api_secret, query.encode("utf-8"), hashlib.sha256).hexdigest()
        return signed

    # --- public API ---------------------------------------------------------
    async def get(self, path: str, params: Mapping[str, Any] | None = None, *, signed: bool = False) -> Any:
        return await bounded_read(self._request("GET", path, dict(params or {}), signed=signed))

    async def post(self, path: str, params: Mapping[str, Any], *, signed: bool = True) -> Any:
        return await self._request("POST", path, dict(params), signed=signed)

    async def delete(self, path: str, params: Mapping[str, Any], *, signed: bool = True) -> Any:
        return await self._request("DELETE", path, dict(params), signed=signed)

    # --- core ---------------------------------------------------------------
    async def _request(self, method: str, path: str, params: dict[str, Any], *, signed: bool) -> Any:
        method = method.upper()
        mutating = method in {"POST", "PUT", "DELETE"}
        delay = 0.5
        last_error: Exception | None = None
        request_id = uuid4().hex
        # Only the resident monitor may use more of its outer 60 s deadline after
        # repeated connection failures. Never grant extra HTTP, read or write retries.
        monitor_get = (
            method == "GET" and monitoring_reads() and self._guard is not None and self._guard.mainnet is not None
        )
        connect_only = monitor_get and self._max_retries > 0
        attempts = self._max_retries + 1
        for attempt in range(attempts + (4 if connect_only else 0)):
            if time.monotonic() < self._retry_not_before:
                raise VenueError("venue Retry-After window is still active", retryable=False)
            check = submission_check.get()
            if mutating:
                if self._guard is not None:
                    self._guard.authorize(method, path, params)
                    if (
                        method == "POST"
                        and path in {"/fapi/v1/order", "/fapi/v1/batchOrders", "/fapi/v1/algoOrder"}
                        and not is_risk_reducing(method, path, params)
                        and not self.entry_capacity()
                    ):
                        raise VenueError("mainnet entry deferred for request capacity", retryable=False)
                if check is not None:
                    check()
            payload = self._sign(params) if signed else {k: v for k, v in params.items() if v is not None}
            retry_after: float | None = None
            with NetworkAttempt(method, self.rest_url, path, attempt + 1, self._trust_env, request_id) as evidence:
                try:
                    if method == "GET":
                        timeout = self._client.timeout
                        if monitor_get:
                            # Limit only connect/TLS. The 60 s monitor deadline and GET retry guards still apply.
                            timeout = httpx.Timeout(timeout)
                            timeout.connect = min(4.0, timeout.connect if timeout.connect is not None else 4.0)
                        # Only the GET socket pool differs. Signing, quota, clock and backoff remain shared.
                        pool = self._monitor_pool() if monitor_get else self._client
                        response = await pool.get(
                            path, params=payload, extensions={"trace": evidence.async_trace}, timeout=timeout
                        )
                    elif method == "DELETE":
                        response = await self._client.delete(
                            path, params=payload, extensions={"trace": evidence.async_trace}
                        )
                    else:
                        response = await self._client.request(
                            method, path, data=payload, extensions={"trace": evidence.async_trace}
                        )
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, httpx.PoolTimeout) as exc:
                    # nothing was sent: safe to retry for reads and writes alike.  `ProxyError` is the local
                    # proxy refusing the CONNECT (its 503), so the tunnel to the venue never opened, and
                    # `PoolTimeout` never got a connection.  Neither subclasses the two before them, so until
                    # 2026-09-25 a proxy 503 on an order read as "maybe sent" while the same 503 on a read
                    # was retried.
                    last_error = exc
                    evidence.failure(exc)
                    self._note_transport_failure(exc)
                except httpx.TransportError as exc:
                    connect_only = False
                    self._note_transport_failure(exc)
                    evidence.failure(exc)
                    if mutating:
                        raise _ambiguous(f"{type(exc).__name__} after sending {method} {path}", params) from exc
                    last_error = exc
                else:
                    connect_only = False
                    evidence.response(response.status_code)
                    self.consecutive_transport_failures = 0
                    self._read_rate_headers(response.headers)
                    outcome = self._interpret(response, method, path, params)
                    if outcome.retry_after is None:
                        return outcome.data
                    if outcome.resync_clock:
                        await self.sync_clock()
                    last_error = outcome.error
                    if outcome.error is not None:
                        evidence.failure(outcome.error)
                    retry_after = outcome.retry_after
                    delay = max(delay, outcome.retry_after)
                if attempt + 1 >= attempts + (4 if connect_only else 0):
                    break
                wait = delay + random.uniform(0.0, 0.25)
                with evidence.backoff(wait, retry_after):
                    if check is not None:
                        check()
                    if read_deadline() is None and wait > MAX_RETRY_BACKOFF_SECONDS:
                        raise VenueError("retry wait exceeds the 20s recovery backoff limit", retryable=True)
                    await bounded_read(asyncio.sleep(wait))
                delay = min(delay * 2.0, 20.0)
        if isinstance(last_error, VenueError):
            raise last_error
        raise VenueError(f"{method} {path} failed after {attempt + 1} attempts: {last_error}", retryable=True)

    class _Outcome:
        __slots__ = ("data", "error", "resync_clock", "retry_after")

        def __init__(
            self,
            data: Any = None,
            error: VenueError | None = None,
            retry_after: float | None = None,
            resync_clock: bool = False,
        ) -> None:
            self.data = data
            self.error = error
            self.retry_after = retry_after
            self.resync_clock = resync_clock

    def _interpret(self, response: httpx.Response, method: str, path: str, params: Mapping[str, Any]) -> _Outcome:
        mutating = method in {"POST", "PUT", "DELETE"}
        status = response.status_code
        if mutating and (status >= 500 or status == BACKEND_TIMEOUT_HTTP):
            raise _ambiguous(f"HTTP {status} for {method} {path}", params)
        try:
            body = response.json()
        except ValueError:
            body = None
        code = (
            int(body.get("code", 0))
            if isinstance(body, dict) and str(body.get("code", "")).lstrip("-").isdigit()
            else 0
        )
        message = str(body.get("msg", "")) if isinstance(body, dict) else response.text[:200]
        if status in RETRYABLE_HTTP:
            retry_after = (
                retry_after_seconds(
                    response.headers.get("Retry-After"),
                    date_header=response.headers.get("Date"),
                    now=self._timestamp_ms() / 1000,
                )
                or 2.0
            )
            if status in {418, 429} and retry_after > MAX_RETRY_BACKOFF_SECONDS:
                self._retry_not_before = max(self._retry_not_before, time.monotonic() + retry_after)
            return self._Outcome(
                error=VenueError(f"HTTP {status}: {message}", code=code or status, retryable=True),
                retry_after=retry_after,
            )
        if status == BACKEND_TIMEOUT_HTTP or code == BACKEND_TIMEOUT_CODE:
            if mutating:
                raise _ambiguous(f"backend timeout (HTTP {status}, code {code}) for {method} {path}", params)
            return self._Outcome(
                error=VenueError(message or f"HTTP {status}", code=code or status, retryable=True), retry_after=2.0
            )
        if status >= 400 or code < 0:
            if code == CLOCK_SKEW_CODE:
                return self._Outcome(
                    error=VenueError(message, code=code, retryable=True), retry_after=0.2, resync_clock=True
                )
            if code in RETRYABLE_CODES:
                return self._Outcome(error=VenueError(message, code=code, retryable=True), retry_after=2.0)
            raise VenueError(
                f"{message or 'venue rejected request'} (code {code}, http {status})",
                code=code or status,
                retryable=False,
            )
        return self._Outcome(data=body)

    def _note_transport_failure(self, exc: Exception) -> None:
        """Count a transport failure, and say so once per run of them.

        The counter has existed since the first version and nothing has ever read it, so a path to the
        venue that had gone away showed up only as per-request retry noise with nothing saying the
        failures were CONSECUTIVE - which is the part that separates "the venue blipped" from "the
        local proxy on :1082 is 503-ing again".  Fires on the crossing only (`==`, not `>=`), so an
        outage lasting an hour prints one line rather than one per attempt; the success path already
        resets the counter, which re-arms it.
        """
        self.consecutive_transport_failures += 1
        if self.consecutive_transport_failures == TRANSPORT_FAILURE_WARN:
            logger.warning(
                "%d consecutive transport failures reaching %s (latest: %s); this client retries but does "
                "not route around it",
                self.consecutive_transport_failures,
                self.rest_url,
                type(exc).__name__,
            )

    def _read_rate_headers(self, headers: httpx.Headers) -> None:
        minute = self._timestamp_ms() // 60000
        try:
            weight = int(headers["x-mbx-used-weight-1m"])
        except (KeyError, ValueError):
            self._minute_weight = None
        else:
            if weight < 0:
                self._minute_weight = None
            else:
                self._minute_peak = max(weight, self._minute_peak) if minute == self._weight_minute else weight
                self._weight_minute = minute
                self._minute_weight = self._minute_peak
        for key, value in headers.items():
            if key.lower().startswith("x-mbx-used-weight-"):
                try:
                    self.used_weight = int(value)
                except ValueError:
                    continue
                # Edge-triggered alert, rearmed on the next low reading.
                over = self.used_weight >= USED_WEIGHT_WARN
                if over and not self._weight_warned:
                    logger.warning(
                        "request weight %d (%s) is past the %d mark; watch for HTTP 429 and Retry-After",
                        self.used_weight,
                        key,
                        USED_WEIGHT_WARN,
                    )
                self._weight_warned = over


def _ambiguous(reason: str, params: Mapping[str, Any]) -> OrderOutcomeUnknown:
    """A write that may have executed, named by the client id the caller will query it by."""
    return OrderOutcomeUnknown(
        reason,
        client_order_id=str(
            params.get("newClientOrderId") or params.get("origClientOrderId") or params.get("clientAlgoId") or ""
        ),
        symbol=str(params.get("symbol", "")),
    )
