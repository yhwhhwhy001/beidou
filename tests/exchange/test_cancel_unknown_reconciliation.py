"""Cancellation uncertainty must retain fills and reach a final authoritative query."""

from decimal import Decimal

import httpx
import pytest

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_live.execution import execute_order
from beidou_live.rebalancer import PlannedOrder
from beidou_shared.types import Side
from tests.live.fakes import FakeClock


@pytest.mark.parametrize("cancel_failure", ["503", "timeout"])
@pytest.mark.parametrize("final_state", ["FILLED", "CANCELED", "PARTIALLY_FILLED", "missing", "error", "decreased"])
async def test_cancel_uncertainty_always_queries_and_retains_known_fill(cancel_failure, final_state):
    calls = []
    queries = 0
    ack = {
        "symbol": "BTCUSDT",
        "clientOrderId": "fixture-cancel",
        "orderId": 1,
        "side": "BUY",
        "status": "PARTIALLY_FILLED",
        "executedQty": "0.4",
        "avgPrice": "100",
    }

    def handle(request):
        nonlocal queries
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json=ack)
        if request.method == "DELETE":
            if cancel_failure == "timeout":
                raise httpx.ReadTimeout("fixture", request=request)
            return httpx.Response(503)
        queries += 1
        if queries in {1, 3} or (queries == 4 and final_state == "missing"):
            return httpx.Response(400, json={"code": -2013})
        if queries == 4 and final_state == "error":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                **ack,
                "executedQty": "0.1" if queries == 4 and final_state == "decreased" else "0.6",
                "status": "CANCELED"
                if queries == 4 and final_state == "decreased"
                else final_state
                if queries == 4
                else "PARTIALLY_FILLED",
            },
        )

    client = BinanceRestClient(
        "https://demo-fapi.binance.com", "fixture", "fixture", transport=httpx.MockTransport(handle), max_retries=0
    )
    order = PlannedOrder("BTCUSDT", Side.BUY, Decimal("1"), False, "fixture-cancel", 0.1, 0, 100, 100)
    try:
        report = await execute_order(
            BinanceUsdmVenue(client), order, FakeClock(0), poll_attempts=2, poll_interval_seconds=0
        )
        assert calls == ["GET", "POST", "GET", "GET", "DELETE", "GET"]
        assert report.ack.executed_qty == Decimal("0.6")
        assert report.status == {"FILLED": "FILLED", "CANCELED": "PARTIAL"}.get(final_state, "UNKNOWN")
        if report.status == "UNKNOWN":
            assert report.error
    finally:
        await client.aclose()


@pytest.mark.parametrize("price_response", ["503", "smaller", "nonterminal", "missing"])
async def test_price_lookup_failure_cannot_erase_a_confirmed_fill(price_response):
    calls = []
    ack = {
        "symbol": "BTCUSDT",
        "clientOrderId": "fixture-price",
        "orderId": 1,
        "side": "BUY",
        "status": "FILLED",
        "executedQty": "1",
        "avgPrice": "0",
    }

    def handle(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json=ack)
        if len(calls) == 1 or price_response == "missing":
            return httpx.Response(400, json={"code": -2013})
        if price_response == "503":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                **ack,
                "executedQty": "0.1" if price_response == "smaller" else "1",
                "status": "NEW" if price_response == "nonterminal" else "FILLED",
                "avgPrice": "100",
            },
        )

    client = BinanceRestClient(
        "https://demo-fapi.binance.com", "fixture", "fixture", transport=httpx.MockTransport(handle), max_retries=0
    )
    order = PlannedOrder("BTCUSDT", Side.BUY, Decimal("1"), False, "fixture-price", 0.1, 0, 100, 100)
    try:
        report = await execute_order(BinanceUsdmVenue(client), order, FakeClock(0))
        assert calls == ["GET", "POST", "GET"]
        assert report.status == "FILLED" and report.ack.executed_qty == Decimal("1")
        assert report.ack.avg_price == 0 and report.error
    finally:
        await client.aclose()
