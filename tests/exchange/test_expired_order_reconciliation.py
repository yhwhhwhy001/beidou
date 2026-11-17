"""A submitted partial order must still cancel and reconcile after its cycle expires."""

from __future__ import annotations

from decimal import Decimal

import httpx

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_live.execution import execute_order
from beidou_live.rebalancer import PlannedOrder
from beidou_shared.submission import checked_submission, submission_check
from beidou_shared.types import Side
from tests.live.fakes import FakeClock


async def test_a_partial_order_cancels_and_reconciles_after_the_submission_window() -> None:
    clock = FakeClock(0)
    methods: list[str] = []
    submitted = canceled = False
    acknowledgement = {
        "symbol": "BTCUSDT",
        "clientOrderId": "fixture-partial",
        "orderId": 1,
        "side": "BUY",
        "status": "NEW",
        "executedQty": "0.001",
        "avgPrice": "60000",
    }

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal submitted, canceled
        methods.append(request.method)
        if request.method == "POST":
            submitted = True
            clock.advance(100)
            return httpx.Response(200, json=acknowledgement)
        if request.method == "DELETE":
            canceled = True
            return httpx.Response(200, json={**acknowledgement, "status": "CANCELED"})
        if not submitted:
            return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist"})
        return httpx.Response(200, json={**acknowledgement, "status": "CANCELED" if canceled else "NEW"})

    def check_window() -> None:
        if clock.now_ms() > 90_000:
            raise TimeoutError("submission window expired")

    client = BinanceRestClient(
        "https://demo-fapi.binance.com",
        "fixture-key",
        "fixture-secret",
        transport=httpx.MockTransport(respond),
        max_retries=0,
    )
    venue = BinanceUsdmVenue(client)
    order = PlannedOrder(
        symbol="BTCUSDT",
        side=Side.BUY,
        quantity=Decimal("0.002"),
        reduce_only=False,
        client_order_id="fixture-partial",
        target_weight=0.012,
        current_notional=0.0,
        target_notional=120.0,
        price=60_000.0,
    )
    try:
        with checked_submission(check_window):
            report = await execute_order(
                venue, order, clock, poll_attempts=1, poll_interval_seconds=0, before_submit=check_window
            )
            assert submission_check.get() is check_window
        assert canceled
        assert methods == ["GET", "POST", "GET", "DELETE", "GET"]
        assert report.status == "PARTIAL"
        assert report.ack is not None and report.ack.executed_qty == Decimal("0.001")
        assert submission_check.get() is None
    finally:
        await venue.aclose()
