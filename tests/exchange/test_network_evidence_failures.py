from __future__ import annotations

import asyncio
import json
import logging
import socket
import ssl

import httpx
import pytest

from beidou_data.binance_public import AsyncPublicClient
from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_shared.network_evidence import NetworkAttempt, capture_network, network_readings
from beidou_shared.submission import read_budget


@pytest.mark.parametrize(
    "error,kind", [(httpx.ProxyError("private"), "proxy_connect"), (httpx.PoolTimeout("private"), "pool_wait")]
)
def test_pool_and_proxy_are_distinct(error, kind):
    with capture_network():
        with NetworkAttempt("GET", "https://fapi.binance.com", "/fapi/v1/time", 1, False) as evidence:
            evidence.failure(error)
        assert network_readings()[0]["failure_kind"] == kind


@pytest.mark.parametrize("cause,kind", [(socket.gaierror("private"), "dns"), (ssl.SSLError("private"), "tls")])
def test_connect_error_cause_identifies_dns_or_tls(cause, kind):
    error = httpx.ConnectError("private")
    error.__cause__ = cause
    with capture_network():
        with NetworkAttempt("GET", "https://fapi.binance.com", "/fapi/v1/time", 1, False) as evidence:
            evidence.failure(error)
        assert network_readings()[0]["failure_kind"] == kind


def test_logger_failure_cannot_replace_original_exception(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("observer failure")

    monkeypatch.setattr("beidou_shared.network_evidence.logger.info", fail)
    with (
        pytest.raises(ValueError, match="original"),
        NetworkAttempt("GET", "https://fapi.binance.com", "/fapi/v1/time", 1, False),
    ):
        raise ValueError("original")


@pytest.mark.asyncio
async def test_backoff_cancellation_retains_attempt_and_budget(caplog):
    caplog.set_level(logging.INFO, logger="beidou.network")
    client = AsyncPublicClient(trust_env=False)
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        base_url=client.base_url,
        transport=httpx.MockTransport(lambda request: httpx.Response(429, headers={"Retry-After": "10"})),
    )
    try:
        with capture_network():
            with pytest.raises(TimeoutError), read_budget(0.02):
                await client.server_time_ms()
            row = network_readings()[0]
            assert row["outcome"] == "cancelled"
            assert row["failure_kind"] == "venue_http"
            assert row["retry_after_seconds"] == 10
            assert row["backoff_elapsed_ms"] < 500
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_captures_do_not_mix_attempts():
    async def one(path):
        with capture_network():
            with NetworkAttempt("GET", "https://fapi.binance.com", path, 1, False):
                await asyncio.sleep(0)
            return network_readings()

    a, b = await asyncio.gather(one("/fapi/v1/time"), one("/fapi/v1/klines"))
    assert len(a) == len(b) == 1
    assert a[0]["path"] == "/fapi/v1/time" and b[0]["path"] == "/fapi/v1/klines"


@pytest.mark.asyncio
async def test_signed_retry_then_success_and_retry_after_reset(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="beidou.network")
    calls = []

    async def no_sleep(seconds):
        return None

    async def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={"code": -1003})
        if len(calls) == 2:
            raise httpx.PoolTimeout("private")
        return httpx.Response(200, json={"serverTime": 9})

    monkeypatch.setattr("beidou_exchange.binance_usdm.rest_client.asyncio.sleep", no_sleep)
    client = BinanceRestClient(
        "https://demo-fapi.binance.com", "example", "example", transport=httpx.MockTransport(handle), trust_env=False
    )
    try:
        with capture_network():
            assert await client.get("/fapi/v1/time") == {"serverTime": 9}
            rows = network_readings()
    finally:
        await client.aclose()
    assert len(rows) == 3 and rows[0]["retry_after_seconds"] == 2
    assert rows[1]["retry_after_seconds"] is None and rows[1]["failure_kind"] == "pool_wait"
    assert rows[2]["outcome"] == "ok"
    assert len({row["request_id"] for row in rows}) == 1
    assert all("private" not in json.dumps(row) for row in rows)


@pytest.mark.asyncio
async def test_http_status_failure_keeps_venue_category():
    client = AsyncPublicClient(max_retries=0)
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        base_url=client.base_url, transport=httpx.MockTransport(lambda request: httpx.Response(503))
    )
    try:
        with capture_network():
            with pytest.raises(httpx.HTTPStatusError):
                await client.server_time_ms()
            row = network_readings()[0]
            assert row["failure_kind"] == "venue_http" and row["status_code"] == 503
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_same_endpoint_retry_chains_have_distinct_ids(monkeypatch):
    counts = {}
    original_sleep = asyncio.sleep

    async def no_wait(seconds):
        await original_sleep(0)

    async def handle(request):
        symbol = request.url.params["symbol"]
        counts[symbol] = counts.get(symbol, 0) + 1
        await original_sleep(0)
        return httpx.Response(503 if counts[symbol] == 1 else 200, json={"value": symbol})

    monkeypatch.setattr("beidou_data.binance_public.asyncio.sleep", no_wait)
    client = AsyncPublicClient(max_retries=1, trust_env=False)
    await client._client.aclose()
    client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(handle))
    try:
        with capture_network():
            await asyncio.gather(
                client.get("/fapi/v1/klines", {"symbol": "A"}),
                client.get("/fapi/v1/klines", {"symbol": "B"}),
            )
            rows = network_readings()
    finally:
        await client.aclose()
    ids = {row["request_id"] for row in rows}
    assert len(ids) == 2 and len(rows) == 4
    assert all(sorted(row["attempt"] for row in rows if row["request_id"] == key) == [1, 2] for key in ids)


@pytest.mark.asyncio
async def test_proxy_error_survives_cancellation_during_backoff():
    def fail(request):
        raise httpx.ProxyError("private")

    client = AsyncPublicClient(trust_env=False)
    await client._client.aclose()
    client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(fail))
    try:
        with capture_network():
            with pytest.raises(TimeoutError), read_budget(0.02):
                await client.server_time_ms()
            row = network_readings()[0]
            assert row["outcome"] == "cancelled"
            assert row["error_class"] == "ProxyError" and row["failure_kind"] == "proxy_connect"
            assert row["completion_error_class"] == "CancelledError"
    finally:
        await client.aclose()
