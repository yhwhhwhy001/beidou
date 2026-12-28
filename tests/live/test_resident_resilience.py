import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import beidou_live.resident as resident
from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_shared.submission import monitor_connections
from tests.live.test_resident_quota import desk as desk
from tests.live.test_resident_quota import setup as setup


async def test_isolated_pool_with_shared_quota(monkeypatch):
    routes = []
    original = httpx.AsyncClient

    def fake_client(**kw):
        expiry = kw.get("limits", httpx.Limits()).keepalive_expiry

        def route(req):
            routes.append((req.method, expiry))
            return httpx.Response(200, json=[], headers={"x-mbx-used-weight-1m": "1901"})

        return original(**{**kw, "transport": httpx.MockTransport(route)})

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    c = BinanceRestClient("https://demo-fapi.binance.com", "fixture", "fixture", trust_env=False)
    monkeypatch.setattr(c, "_guard", SimpleNamespace(mainnet=True, authorize=lambda *a: None))
    monkeypatch.setattr(c, "_timestamp_ms", lambda: 60000)
    try:
        with monitor_connections():
            await c.get("/fapi/v1/openOrders", signed=True)
            assert not c.entry_capacity()
            await c.post("/fapi/v1/order", {"reduceOnly": "true"})
            await c.delete("/fapi/v1/order", {})
        await c.get("/fapi/v1/time")
        assert routes == [("GET", 90), ("POST", 5), ("DELETE", 5), ("GET", 5)]
    finally:
        await c.aclose()
    assert c._monitor_client.is_closed and c._client.is_closed


@pytest.mark.parametrize("fault", ["stale", "slow", "persistent", "conflict", "clean"])
async def test_monitor_recovery(desk, monkeypatch, fault):
    e, server, *_ = desk
    client = e.venue.rest_client
    tr = client._client._transport
    original = tr.handler
    seen = []
    alerts = []

    async def observe(text, **kw):
        alerts.append(kw.get("key"))
        return True

    async def route(req):
        assert req.method == "GET"
        if req.url.path.endswith("/openOrders"):
            seen.append(req.method)
            if fault == "stale" and len(seen) == 1:
                raise httpx.RemoteProtocolError("stale keepalive")
            if fault == "slow" and len(seen) == 1:
                await asyncio.sleep(0.055)
            if fault == "persistent":
                await asyncio.Event().wait()
            if fault == "conflict":
                return httpx.Response(403, json={"code": -2015, "msg": "private-error-do-not-echo"})
        return await original(req)

    monkeypatch.setattr(e.alerts, "send", observe)
    monkeypatch.setattr(tr, "handler", route)
    monkeypatch.setattr(client, "_max_retries", 3)
    monkeypatch.setattr(resident, "MONITOR_WARNING_SECONDS", 0.025, raising=False)
    if fault == "persistent":
        monkeypatch.setattr(resident, "MONITOR_TIMEOUT_SECONDS", 0.1)
    blocked = fault in ("conflict", "persistent")
    if blocked:
        with pytest.raises(MainnetExecutionBlocked):
            await e.monitor()
        assert e.config.kill_switch_path.exists()
    else:
        await e.monitor()
        assert not e.config.kill_switch_path.exists()
    raw = (e.store.directory / "resident-monitor.json").read_text()
    assert "private-error-do-not-echo" not in raw
    row = json.loads(raw)
    assert row["phase"] == ("ERROR" if blocked else "MONITORING")
    assert row["diagnostics"]["attempts"] > 0
    assert row["diagnostics"]["elapsed_ms"] >= 0
    assert not server.ordinary_writes and not server.native.mutations
    if fault in ("slow", "stale", "persistent"):
        assert alerts.count("resident-unverified") == 1
    if fault in ("slow", "stale"):
        assert row["diagnostics"]["rechecked"] and len(seen) >= 2
    if fault == "conflict":
        assert len(seen) == 1 and row["diagnostics"]["http_error"] == 403
    if fault == "clean":
        assert len(seen) == 1 and not alerts and not row["diagnostics"]["rechecked"]


async def test_recheck_conflict_cannot_resume(desk, monkeypatch):
    e, server, *_ = desk
    real = e._check_mainnet_open_orders
    calls = 0

    async def first_slow_then_stop():
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(0.05)
            return await real()
        raise MainnetExecutionBlocked("manual order")

    monkeypatch.setattr(e, "_check_mainnet_open_orders", first_slow_then_stop)
    monkeypatch.setattr(resident, "MONITOR_WARNING_SECONDS", 0.01)
    with pytest.raises(MainnetExecutionBlocked):
        await e.monitor()
    assert calls == 2 and e.config.kill_switch_path.exists()
    assert not server.ordinary_writes and not server.native.mutations


async def test_slow_alert_failure_is_not_a_trade_failure(desk, monkeypatch):
    e, server, *_ = desk
    original = e._check_mainnet_open_orders

    async def wait():
        await asyncio.sleep(0.015)
        return await original()

    async def offline(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(e.alerts, "send", offline)
    monkeypatch.setattr(e, "_check_mainnet_open_orders", wait)
    monkeypatch.setattr(resident, "MONITOR_WARNING_SECONDS", 0.005)
    await e.monitor()
    event = json.loads((e.store.directory / "resident-monitor.json").read_text())
    assert event["diagnostics"]["notice_delivered"] is False
    assert event["phase"] == "MONITORING" and not server.ordinary_writes
