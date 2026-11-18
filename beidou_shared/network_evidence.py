"""Task-local, credential-free evidence for individual HTTP attempts."""

from __future__ import annotations

import json
import logging
import socket
import ssl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

logger = logging.getLogger("beidou.network")
_readings: ContextVar[list[dict[str, Any]] | None] = ContextVar("network_readings", default=None)
_HOSTS = {"fapi.binance.com", "demo-fapi.binance.com", "testnet.binancefuture.com", "api.binance.com"}
_PATHS = {
    "/fapi/v1/time",
    "/fapi/v1/exchangeInfo",
    "/fapi/v1/klines",
    "/fapi/v1/fundingRate",
    "/fapi/v1/premiumIndex",
    "/fapi/v1/ticker/24hr",
    "/fapi/v1/order",
    "/fapi/v1/openOrders",
    "/fapi/v1/allOpenOrders",
    "/fapi/v1/leverage",
    "/fapi/v1/leverageBracket",
    "/fapi/v1/positionSide/dual",
    "/fapi/v1/income",
    "/fapi/v1/userTrades",
    "/fapi/v2/account",
    "/fapi/v2/positionRisk",
    "/api/v3/klines",
    "/api/v3/exchangeInfo",
    "/futures/data/openInterestHist",
    "/futures/data/topLongShortAccountRatio",
    "/futures/data/topLongShortPositionRatio",
    "/futures/data/globalLongShortAccountRatio",
    "/futures/data/takerlongshortRatio",
}
_PHASES = {
    "connect_tcp": "dns_tcp",
    "start_tls": "tls",
    "send_request_headers": "send_headers",
    "send_request_body": "send_body",
    "receive_response_headers": "response_headers",
    "receive_response_body": "response_body",
}


@contextmanager
def capture_network() -> Iterator[None]:
    token = _readings.set([])
    try:
        yield
    finally:
        _readings.reset(token)


def network_readings() -> list[dict[str, Any]]:
    rows = _readings.get()
    return [] if rows is None else rows


def _failure_kind(error: BaseException) -> str:
    current: BaseException | None = error
    kind = "other"
    names = {
        "ProxyError": "proxy_connect",
        "PoolTimeout": "pool_wait",
        "ConnectTimeout": "dns_tcp",
        "ConnectError": "dns_tcp",
        "ReadTimeout": "response_read",
        "ReadError": "response_read",
        "WriteTimeout": "request_write",
        "WriteError": "request_write",
        "CancelledError": "cancelled",
    }
    for _ in range(8):
        if isinstance(current, socket.gaierror):
            return "dns"
        if isinstance(current, ssl.SSLError):
            return "tls"
        if current is None:
            break
        if kind == "other":
            kind = names.get(type(current).__name__, "other")
        current = current.__cause__ or current.__context__
    return kind


class NetworkAttempt:
    """httpcore's connect event includes DNS; absent setup events do not measure zero setup time.

    Only event names and clocks enter this record. Trace kwargs, request/response data and exception
    messages may carry credentials, so they are never copied. Evidence failures cannot change execution.
    """

    def __init__(
        self,
        method: str,
        base_url: str,
        path: str,
        attempt: int,
        trust_env: bool,
        request_id: str | None = None,
    ) -> None:
        host = urlsplit(base_url).hostname
        endpoint = urlsplit(path).path
        self.row: dict[str, Any] = {
            "request_id": request_id or uuid4().hex,
            "method": method,
            "host": host if host in _HOSTS else "other",
            "path": endpoint if endpoint in _PATHS else "other",
            "attempt": attempt,
            "trust_env": trust_env,
            "phases_ms": {},
            "outcome": "ok",
            "status_code": None,
            "connection_setup": "reused_or_unobserved",
            "pre_transport_wait_upper_bound_ms": None,
            "retry_after_seconds": None,
        }
        self._started = 0.0
        self._wall = 0.0
        self._first_trace = False
        self._phases: dict[str, float] = {}

    def __enter__(self) -> NetworkAttempt:
        self._started, self._wall = time.monotonic(), time.time()
        self.row["started_ms"] = round(self._wall * 1000)
        return self

    def trace(self, name: str, info: dict[str, Any]) -> None:
        try:
            now = time.monotonic()
            if not self._first_trace:
                self.row["pre_transport_wait_upper_bound_ms"] = max(0.0, (now - self._started) * 1000)
                self._first_trace = True
            parts = name.split(".")
            phase = _PHASES.get(parts[-2])
            if phase is None:
                return
            if phase == "dns_tcp":
                self.row["connection_setup"] = "observed"
            if parts[-1] == "started":
                self._phases[name.rsplit(".", 1)[0]] = now
            elif parts[-1] in {"complete", "failed"}:
                if parts[-1] == "failed":
                    self.row["failed_phase"] = phase
                start = self._phases.pop(name.rsplit(".", 1)[0], None)
                if start is not None:
                    values = self.row["phases_ms"]
                    values[phase] = values.get(phase, 0.0) + max(0.0, (now - start) * 1000)
        except Exception:
            self.row["observer_errors"] = self.row.get("observer_errors", 0) + 1

    async def async_trace(self, name: str, info: dict[str, Any]) -> None:
        self.trace(name, info)

    def response(self, status_code: int) -> None:
        self.row["status_code"] = status_code
        if status_code >= 400:
            self.row.update(outcome="error", failure_kind="venue_http")

    def failure(self, error: BaseException) -> None:
        kind = _failure_kind(error)
        if kind == "other" and (self.row.get("status_code") or 0) >= 400:
            kind = "venue_http"
        if kind == "dns_tcp" and self.row.get("failed_phase") == "tls":
            kind = "tls"
        self.row.update(outcome="error", error_class=type(error).__name__, failure_kind=kind)

    @contextmanager
    def backoff(self, seconds: float, retry_after: float | None = None) -> Iterator[None]:
        self.row.update(outcome="retry", backoff_requested_seconds=seconds, retry_after_seconds=retry_after)
        start = time.monotonic()
        try:
            yield
        finally:
            self.row["backoff_elapsed_ms"] = max(0.0, (time.monotonic() - start) * 1000)

    def __exit__(
        self, error_type: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        try:
            if error is not None:
                if self.row.get("failure_kind") and "backoff_requested_seconds" in self.row:
                    self.row.update(completion_error_class=type(error).__name__, outcome="error")
                else:
                    self.failure(error)
                if type(error).__name__ in {"OrderOutcomeUnknown", "CancelledError"}:
                    self.row["outcome"] = "unknown" if type(error).__name__ == "OrderOutcomeUnknown" else "cancelled"
            elapsed = max(0.0, (time.monotonic() - self._started) * 1000)
            wall = (time.time() - self._wall) * 1000
            self.row.update(
                completed_ms=round(time.time() * 1000),
                elapsed_ms=elapsed,
                wall_elapsed_ms=wall,
                wall_monotonic_gap_ms=wall - elapsed,
            )
            rows = _readings.get()
            if rows is not None and len(rows) < 1024:
                rows.append(self.row)
            logger.info(json.dumps(self.row, sort_keys=True))
        except Exception:
            # Instrumentation, including a failing logging handler, cannot replace an order outcome.
            pass
