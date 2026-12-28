from contextlib import aclosing
from decimal import Decimal

import httpx
import pytest

from beidou_shared.types import VenueError
from scripts import testnet_preflight
from scripts.testnet_preflight import HOST, KEY_NAMES, ReadOnlyTestnet, account_preflight, size_at_mark


def test_public_quantity_uses_market_step_and_rounds_up():
    contract = {
        "symbol": "XRPUSDT",
        "quoteAsset": "USDT",
        "marginAsset": "USDT",
        "contractType": "PERPETUAL",
        "status": "TRADING",
        "orderTypes": ["MARKET", "STOP_MARKET"],
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": ".0001"},
            {"filterType": "LOT_SIZE", "stepSize": ".01", "minQty": ".01"},
            {"filterType": "MARKET_LOT_SIZE", "stepSize": ".1", "minQty": ".1", "maxQty": "100"},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
        ],
    }
    row = size_at_mark(contract, Decimal("1.97"))
    assert Decimal(row["minimum_market_quantity_at_mark"]) == Decimal("2.6")
    assert Decimal(row["notional_at_mark"]) == Decimal("5.122")
    contract["filters"].pop()
    with pytest.raises(KeyError):
        size_at_mark(contract, Decimal("1.97"))


@pytest.mark.parametrize("have_dedicated_pair", [False, True])
async def test_no_fallback_to_existing_demo_key(monkeypatch, have_dedicated_pair):
    monkeypatch.setenv("BEIDOU_BINANCE_API_KEY", "demo-fixture")
    for name in KEY_NAMES:
        monkeypatch.delenv(name, raising=False)
    if have_dedicated_pair:
        monkeypatch.setenv(KEY_NAMES[0], "demo-fixture")
        monkeypatch.setenv(KEY_NAMES[1], "fixture-secret")

    def forbidden(*args, **kwargs):
        pytest.fail("must reject credentials before opening a client")

    monkeypatch.setattr(testnet_preflight, "ReadOnlyTestnet", forbidden)
    with pytest.raises(ValueError):
        await testnet_preflight.run("XRPUSDT")


@pytest.mark.parametrize("issue", [None, "open", "hedge", "position_disagreement", "bad_order_book"])
async def test_only_signed_readback_checks_account(issue):
    account = {
        "positions": [],
        "totalWalletBalance": "100",
        "availableBalance": "100",
        "totalMarginBalance": "100",
        "canTrade": True,
        "totalInitialMargin": "0",
    }
    position_risk = []
    if issue == "position_disagreement":
        position_risk = [{"symbol": "XRPUSDT", "positionAmt": "1", "isolated": False}]
    responses = {
        "/fapi/v1/time": {"serverTime": 1797848525487},
        "/fapi/v2/account": account,
        "/fapi/v2/positionRisk": position_risk,
        "/fapi/v1/openOrders": {} if issue == "bad_order_book" else ([{}] if issue == "open" else []),
        "/fapi/v1/openAlgoOrders": [],
        "/fapi/v1/positionSide/dual": {"dualSidePosition": issue == "hedge"},
        "/fapi/v1/multiAssetsMargin": {"multiAssetsMargin": False},
        "/fapi/v1/symbolConfig": [{"symbol": "XRPUSDT", "leverage": 3}],
    }
    requests = []

    def handler(request):
        assert str(request.url).startswith(HOST + "/")
        assert request.method == "GET"
        assert ("signature" in request.url.params) == (request.url.path != "/fapi/v1/time")
        requests.append(request.url.path)
        return httpx.Response(200, json=responses[request.url.path])

    async with aclosing(ReadOnlyTestnet("fixture", "fixture", transport=httpx.MockTransport(handler))) as client:
        with pytest.raises(VenueError, match="only testnet reads"):
            await client.post("/fapi/v1/order", {"symbol": "XRPUSDT"})
        with pytest.raises(VenueError, match="only testnet reads"):
            await client.delete("/fapi/v1/algoOrder", {"clientAlgoId": "fixture"})
        with pytest.raises(VenueError, match="only testnet reads"):
            await client.get("https://fapi.binance.com/fapi/v2/account", signed=True)
        assert not requests
        if issue == "bad_order_book":
            with pytest.raises(VenueError, match="ordinary order book unreadable"):
                await account_preflight(client, "XRPUSDT")
        else:
            result = await account_preflight(client, "XRPUSDT")
            assert result["account_state_checks_pass"] == (issue is None)
            assert result["configured_leverage"] == 3
