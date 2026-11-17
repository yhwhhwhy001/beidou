"""A definite write rejection may wait only within its original cycle window."""

import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_live.execution import execute_order
from beidou_live.rebalancer import PlannedOrder
from beidou_shared.submission import checked_submission, read_budget
from beidou_shared.types import OrderOutcomeUnknown, Side, VenueError


def planned():
    return PlannedOrder("BTCUSDT", Side.BUY, Decimal("1"), False, "example-order", 0.1, 0, 100, 100)


@pytest.mark.asyncio
async def test_execution_carries_deadline_through_neutral_reconciliation_scope():
    sent = []

    async def handle(request):
        sent.append(request.method)
        if request.method == "GET":
            return httpx.Response(400, json={"code": -2013})
        return httpx.Response(429, headers={"Retry-After": "86400"}, json={"code": -1003})

    client = BinanceRestClient(
        "https://demo-fapi.binance.com", "example", "example", transport=httpx.MockTransport(handle)
    )
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError), read_budget(0.02):
            await asyncio.wait_for(
                execute_order(
                    BinanceUsdmVenue(client),
                    planned(),
                    SimpleNamespace(sleep=asyncio.sleep),
                    before_submit=lambda: None,
                ),
                0.3,
            )
        assert time.monotonic() - started < 0.2
        assert sent == ["GET", "POST"]
    finally:
        await client.aclose()


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.asyncio
async def test_safe_retry_wait_respects_active_budget(method):
    calls = []

    async def handle(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "86400"}, json={"code": -1003})

    client = BinanceRestClient(
        "https://demo-fapi.binance.com", "example", "example", transport=httpx.MockTransport(handle)
    )
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError), read_budget(0.02), checked_submission(lambda: None):
            await asyncio.wait_for(client._request(method, "/fapi/v1/order", {}, signed=True), 0.3)
        assert time.monotonic() - started < 0.2 and len(calls) == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize("status", [408, 500, 501, 502, 503, 504])
@pytest.mark.parametrize("header", ["invalid", "Wed, 18 Nov 2026 00:00:00 GMT", "inf"])
@pytest.mark.asyncio
async def test_ambiguous_write_is_classified_before_ancillary_header_or_body(status, header):
    client = BinanceRestClient(
        "https://demo-fapi.binance.com",
        "example",
        "example",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(status, headers={"Retry-After": header}, json={"code": "9" * 5000})
        ),
    )
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.post("/fapi/v1/order", {})
    finally:
        await client.aclose()


@pytest.mark.parametrize("method", ["GET", "DELETE"])
async def test_unbudgeted_recovery_rejects_excessive_retry_wait_without_early_resend(method):
    calls = []

    def handle(request):
        calls.append(request.method)
        return httpx.Response(429, headers={"Retry-After": "86400"}, json={"code": -1003})

    client = BinanceRestClient(
        "https://demo-fapi.binance.com", "fixture", "fixture", transport=httpx.MockTransport(handle)
    )
    try:
        with pytest.raises(VenueError, match="recovery backoff limit"):
            await asyncio.wait_for(client._request(method, "/fapi/v1/order", {}, signed=True), 0.2)
        assert calls == [method]
    finally:
        await client.aclose()


async def test_recovery_poll_cannot_bypass_a_server_retry_after_window():
    calls = []

    def handle(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(400, json={"code": -2013})
        if request.method == "POST":
            return httpx.Response(503)
        return httpx.Response(429, headers={"Retry-After": "86400"}, json={"code": -1003})

    client = BinanceRestClient(
        "https://demo-fapi.binance.com", "fixture", "fixture", transport=httpx.MockTransport(handle)
    )
    try:
        report = await asyncio.wait_for(
            execute_order(
                BinanceUsdmVenue(client), planned(), SimpleNamespace(sleep=asyncio.sleep), poll_interval_seconds=0
            ),
            0.2,
        )
        assert report.status == "UNKNOWN"
        assert calls == ["GET", "POST", "GET"]
    finally:
        await client.aclose()
