"""Transport evidence must explain retries without changing order ambiguity."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from beidou_data.binance_public import AsyncPublicClient, PublicClient
from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_shared.types import OrderOutcomeUnknown


def readings(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [json.loads(row.getMessage()) for row in caplog.records if row.name == "beidou.network"]


def test_sync_public_records_each_retry_and_redacts_request(caplog: pytest.LogCaptureFixture, monkeypatch):
    caplog.set_level(logging.INFO, logger="beidou.network")
    monkeypatch.setattr("beidou_data.binance_public.time.sleep", lambda _: None)
    calls = []

    def handle(request):
        calls.append(request)
        trace = request.extensions.get("trace")
        assert callable(trace), "public request must carry its transport observer"
        trace("connection.connect_tcp.started", {"host": b"sensitive-canary-do-not-log"})
        trace("connection.connect_tcp.complete", {})
        return httpx.Response(503 if len(calls) == 1 else 200, json={"serverTime": 7})

    client = PublicClient(trust_env=False, max_retries=1)
    client._client.close()
    client._client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(handle))
    with client:
        assert client.get("/fapi/v1/time", {"signature": "sensitive-canary-do-not-log"}) == {"serverTime": 7}
    rows = readings(caplog)
    assert [r["attempt"] for r in rows] == [1, 2]
    assert rows[0]["request_id"] == rows[1]["request_id"]
    assert [r["outcome"] for r in rows] == ["retry", "ok"]
    assert rows[0]["status_code"] == 503
    assert rows[0]["phases_ms"]["dns_tcp"] >= 0
    assert rows[0]["backoff_requested_seconds"] > 0
    assert all(r["trust_env"] is False for r in rows)
    assert "sensitive-canary-do-not-log" not in caplog.text


@pytest.mark.asyncio
async def test_async_public_records_reused_or_unobserved_connections(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO, logger="beidou.network")

    async def handle(request):
        trace = request.extensions.get("trace")
        assert callable(trace)
        await trace("http11.receive_response_headers.started", {})
        await trace("http11.receive_response_headers.complete", {})
        return httpx.Response(200, json={"serverTime": 8})

    client = AsyncPublicClient(trust_env=False)
    await client._client.aclose()
    client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(handle))
    try:
        assert await client.server_time_ms() == 8
    finally:
        await client.aclose()
    row = readings(caplog)[0]
    assert row["connection_setup"] == "reused_or_unobserved"
    assert "dns_tcp" not in row["phases_ms"] and "tls" not in row["phases_ms"]
    assert row["pre_transport_wait_upper_bound_ms"] >= 0


@pytest.mark.asyncio
async def test_signed_timeout_remains_unknown_and_one_send(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO, logger="beidou.network")
    calls = []

    async def handle(request):
        calls.append(request)
        trace = request.extensions.get("trace")
        assert callable(trace)
        raise httpx.ReadTimeout("sensitive-canary-do-not-log", request=request)

    client = BinanceRestClient(
        "https://demo-fapi.binance.com",
        "example-key",
        "example-secret",
        trust_env=False,
        transport=httpx.MockTransport(handle),
    )
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.post("/fapi/v1/order", {"symbol": "BTCUSDT", "newClientOrderId": "example-order"})
    finally:
        await client.aclose()
    assert len(calls) == 1
    assert readings(caplog)[0]["outcome"] == "unknown"
    assert "sensitive-canary-do-not-log" not in caplog.text
