"""Read-only connection recovery and visibility of the unchanged quota guard."""

import logging
from types import SimpleNamespace

import httpx
import pytest

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient


def client_with(handler, monkeypatch, timeout=15.0):
    client = BinanceRestClient(
        "https://demo-fapi.binance.com",
        "fixture",
        "fixture",
        timeout_seconds=timeout,
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(client, "_guard", SimpleNamespace(mainnet=True, authorize=lambda *a: None))
    monkeypatch.setattr(client, "_timestamp_ms", lambda: 60000)
    return client


@pytest.mark.parametrize("timeout", [15.0, 1.0])
async def test_reconnect_inside_monitor_preserves_write_timeout(monkeypatch, timeout):
    from beidou_shared.submission import monitor_connections

    attempts = []

    def handle(req):
        attempts.append((req.method, req.extensions["timeout"]["connect"]))
        if len(attempts) == 1:
            raise httpx.ConnectTimeout("transient TLS delay", request=req)
        return httpx.Response(200, json=[], headers={"x-mbx-used-weight-1m": "100"})

    c = client_with(handle, monkeypatch, timeout)
    try:
        with monitor_connections():
            assert await c.get("/fapi/v1/openOrders", signed=True) == []
            await c.post("/fapi/v1/order", {"reduceOnly": "true"})
        await c.get("/fapi/v1/openOrders", signed=True)
        assert attempts == [("GET", min(4, timeout))] * 2 + [("POST", timeout), ("GET", timeout)]
    finally:
        await c.aclose()


async def test_reserve_diagnostics_preserve_threshold_and_staleness(monkeypatch, caplog):
    c = client_with(lambda req: httpx.Response(200, json={}), monkeypatch)
    try:
        with caplog.at_level(logging.WARNING):
            assert not c.entry_capacity(12)
            c._read_rate_headers(httpx.Headers({"x-mbx-used-weight-1m": "900"}))
            assert c.entry_capacity(12)
            c._read_rate_headers(httpx.Headers({"x-mbx-used-weight-1m": "901"}))
            assert not c.entry_capacity(12)
            c._read_rate_headers(httpx.Headers({"x-mbx-used-weight-1m": "1800"}))
            assert not c.entry_capacity(1)
            monkeypatch.setattr(c, "_timestamp_ms", lambda: 120000)
            assert not c.entry_capacity(1)
        for cause in ("weight_unknown", "reserve_exceeded", "weight_high", "weight_stale"):
            assert cause in caplog.text
        assert "weight=901 count=12" in caplog.text and "fixture" not in caplog.text
    finally:
        await c.aclose()


@pytest.mark.parametrize(
    ("first", "second", "allowed", "reads"),
    [
        (None, "900", True, 1),
        (None, "901", False, 1),
        (None, None, False, 1),
        ("901", "1", False, 0),
        ("900", None, True, 0),
        ("invalid", "88", True, 1),
    ],
)
async def test_batch_freshness(first, second, allowed, reads, monkeypatch):
    calls = []

    def handle(req):
        calls.append((req.method, req.url.path))
        return httpx.Response(
            200, json={"serverTime": 60000}, headers={"x-mbx-used-weight-1m": second} if second else {}
        )

    c = client_with(handle, monkeypatch)
    try:
        c._read_rate_headers(httpx.Headers({"x-mbx-used-weight-1m": first} if first else {}))
        assert await c.batch_entry_capacity(12) is allowed
        assert calls == [("GET", "/fapi/v1/time")] * reads
    finally:
        await c.aclose()


async def test_missing_header_does_not_erase_same_minute_peak(monkeypatch):
    c = client_with(
        lambda r: httpx.Response(200, json={"serverTime": 60000}, headers={"x-mbx-used-weight-1m": "12"}), monkeypatch
    )
    try:
        c._read_rate_headers(httpx.Headers({"x-mbx-used-weight-1m": "950"}))
        c._read_rate_headers(httpx.Headers({}))
        assert not await c.batch_entry_capacity(12)
        monkeypatch.setattr(c, "_timestamp_ms", lambda: 120000)
        assert await c.batch_entry_capacity(12)
    finally:
        await c.aclose()


async def test_reserve_probe_transport_error_remains_blocked(monkeypatch):
    def handle(req):
        raise httpx.ConnectTimeout("read unavailable")

    c = client_with(handle, monkeypatch)
    monkeypatch.setattr(c, "_max_retries", 0)
    try:
        assert not await c.batch_entry_capacity(12)
    finally:
        await c.aclose()


@pytest.mark.parametrize(
    ("method", "monitor", "failure", "expected"),
    [
        ("GET", True, "tls", 6),
        ("GET", False, "tls", 4),
        ("POST", True, "tls", 4),
        ("GET", True, "read", 4),
        ("GET", True, "http", 4),
    ],
)
async def test_extra_attempts_only_for_monitor_connect_failures(monkeypatch, method, monitor, failure, expected):
    import asyncio
    from contextlib import nullcontext

    from beidou_shared.submission import monitor_connections
    from beidou_shared.types import VenueError

    seen = []

    async def skip(seconds):
        assert seconds >= 0

    def handle(req):
        seen.append(req.method)
        if len(seen) == 6:
            return httpx.Response(200, json=[])
        if failure == "read":
            raise httpx.ReadTimeout("slow")
        if failure == "http":
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"code": -1003})
        raise httpx.ConnectTimeout("TLS")

    client = client_with(handle, monkeypatch)
    monkeypatch.setattr(asyncio, "sleep", skip)
    try:
        with monitor_connections() if monitor else nullcontext():
            if expected == 6:
                assert await client.get("/fapi/v1/openOrders", signed=True) == []
            else:
                with pytest.raises(VenueError):
                    if method == "GET":
                        await client.get("/fapi/v1/openOrders", signed=True)
                    else:
                        await client.post("/fapi/v1/order", {"reduceOnly": "true"})
        assert seen == [method] * expected
    finally:
        await client.aclose()
