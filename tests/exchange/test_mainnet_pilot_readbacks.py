"""Contract tests for the pilot's signed, read-only USD-M endpoints."""

from pathlib import Path

import httpx
import pytest

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_exchange.guard import WriteGuard
from beidou_shared.types import VenueError
from tests.exchange.test_mainnet_needs_all_three_conditions import MAINNET, _release


async def test_mainnet_leverage_and_all_algo_orders_use_the_documented_signed_gets(tmp_path: Path) -> None:
    paths: list[str] = []
    ordinary = [
        {"symbol": "BTCUSDT", "leverage": 5},
        {"symbol": "ETHUSDT", "leverage": 3},
        {"symbol": "UNSET", "leverage": 0},
    ]
    prior_algo_reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal prior_algo_reads
        assert request.method == "GET"
        assert request.url.host == "fapi.binance.com"
        assert request.headers["X-MBX-APIKEY"] == "k"
        params = request.url.params
        assert params["signature"] and params["timestamp"]
        assert "symbol" not in params
        paths.append(request.url.path)
        if request.url.path == "/fapi/v1/symbolConfig":
            return httpx.Response(200, json=ordinary)
        assert request.url.path == "/fapi/v1/openAlgoOrders"
        prior_algo_reads += 1
        return httpx.Response(200, json=[] if prior_algo_reads == 1 else [{"symbol": "ETHUSDT", "algoId": 1}])

    guard = WriteGuard(MAINNET, mainnet=_release(tmp_path, signed=True, flag=True, named=True))
    venue = BinanceUsdmVenue(BinanceRestClient(MAINNET, "k", "s", guard=guard, transport=httpx.MockTransport(handler)))
    try:
        assert await venue.configured_leverage() == {"BTCUSDT": 5, "ETHUSDT": 3}
        assert not await venue.has_open_algo_orders()
        assert await venue.has_open_algo_orders()
    finally:
        await venue.aclose()
    assert paths == ["/fapi/v1/symbolConfig", "/fapi/v1/openAlgoOrders", "/fapi/v1/openAlgoOrders"]


@pytest.mark.parametrize("probe", ["configured_leverage", "has_open_algo_orders"])
async def test_unknown_readback_envelopes_are_refused(tmp_path: Path, probe: str) -> None:
    guard = WriteGuard(MAINNET, mainnet=_release(tmp_path, signed=True, flag=True, named=True))
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"unexpected": []}))
    venue = BinanceUsdmVenue(BinanceRestClient(MAINNET, "k", "s", guard=guard, transport=transport))
    try:
        with pytest.raises(VenueError, match="did not return a list"):
            await getattr(venue, probe)()
    finally:
        await venue.aclose()
