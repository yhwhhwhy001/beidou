"""Local HTTP fixtures for Binance's parent, child and individual trade lookup."""

from contextlib import aclosing
from decimal import Decimal

import httpx
import pytest

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.guard import GuardError, MainnetRelease, WriteGuard
from beidou_live.conditional_orders import MainnetStopBook, verify_native_income
from beidou_shared.types import VenueError
from scripts.protection import ProtectionBlocked, Stop
from scripts.stop_book import TestnetStopBook

SYMBOL = "BNBUSDT"
ALGO = "/fapi/v1/algoOrder"
ORDER = "/fapi/v1/order"
TRADES = "/fapi/v1/userTrades"


def fixture(stop):
    by_order = {"orderId": 654, "symbol": stop.symbol, "side": stop.side, "positionSide": "BOTH"}
    return {
        ALGO: stop.params()
        | {
            "algoId": 123,
            "orderType": "STOP_MARKET",
            "algoStatus": "FINISHED",
            "actualOrderId": "654",
            "actualQty": "0.10",
            "triggerPrice": f"{Decimal(stop.trigger):.4f}",
        },
        ORDER: by_order
        | {
            "clientOrderId": "venue-generated",
            "reduceOnly": True,
            "type": "MARKET",
            "status": "FILLED",
            "avgPrice": "92.40",
            "executedQty": "0.10",
        },
        TRADES: [
            by_order
            | {
                "id": 111,
                "qty": "0.04",
                "price": "93",
                "realizedPnl": "-.28",
                "commission": ".001",
                "commissionAsset": "BNB",
            },
            by_order
            | {
                "id": 112,
                "qty": "0.06",
                "price": "92",
                "realizedPnl": "-.48",
                "commission": ".002",
                "commissionAsset": "USDT",
            },
        ],
    }


def transport(payloads, calls):
    def read(req):
        assert req.method == "GET"
        assert "signature" in req.url.params
        path = req.url.path
        calls.append(path)
        params = req.url.params
        if path == ALGO:
            assert params["clientAlgoId"] == "bdsl-fixture"
        else:
            assert params["symbol"] == SYMBOL
            assert params["orderId"] == "654"
            assert "origClientOrderId" not in params
        payload = payloads[path]
        return payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)

    return httpx.MockTransport(read)


def mock_client(rows, calls, host="https://demo-fapi.binance.com"):
    return aclosing(BinanceRestClient(host, "fixture", "fixture", transport=transport(rows, calls)))


@pytest.mark.parametrize("side,before", [("SELL", "0.1"), ("BUY", "-0.1")])
async def test_links_trigger_to_distinct_order_and_trades(side, before):
    stop = Stop(SYMBOL, side, "94", "bdsl-fixture")
    calls = []
    async with mock_client(fixture(stop), calls) as client:
        book = TestnetStopBook(client)
        for _ in range(2):
            exit_fill = await book.read_execution(
                stop, position_before=Decimal(before), account_position=Decimal(0), position_readback=Decimal(0)
            )
            assert exit_fill.order_id == "654"
            assert exit_fill.filled_quantity == Decimal(".1")
            assert exit_fill.remaining_quantity == 0
            assert exit_fill.average_fill_price == Decimal("92.4")
            assert exit_fill.trade_ids == (111, 112)
            assert exit_fill.realized_pnl_usdt == Decimal("-.76")
            assert exit_fill.commissions == {"BNB": Decimal(".001"), "USDT": Decimal(".002")}
    assert calls == [ALGO, ORDER, TRADES] * 2


async def test_terminal_partial_reports_residual():
    stop = Stop(SYMBOL, "SELL", "94", "bdsl-fixture")
    rows = fixture(stop)
    rows[ALGO]["actualQty"] = "0.04"
    rows[ORDER].update(status="EXPIRED", executedQty="0.04", avgPrice="93")
    rows[TRADES].pop()
    async with mock_client(rows, [], host="https://testnet.binancefuture.com") as client:
        result = await TestnetStopBook(client).read_execution(
            stop, position_before=Decimal(".1"), account_position=Decimal(".06"), position_readback=Decimal(".06")
        )
        assert result.remaining_quantity == Decimal(".06")
        assert result.filled_quantity == Decimal(".04")


async def test_missing_child_can_be_read_later_without_any_write():
    stop = Stop(SYMBOL, "SELL", "94", "bdsl-fixture")
    rows = fixture(stop)
    child = rows[ORDER]
    rows[ORDER] = httpx.Response(400, json={"code": -2013, "msg": "Order does not exist."})
    calls = []
    quantities = {
        "position_before": Decimal(".1"),
        "account_position": Decimal(0),
        "position_readback": Decimal(0),
    }
    async with mock_client(rows, calls) as client:
        book = TestnetStopBook(client)
        with pytest.raises(VenueError) as failed:
            await book.read_execution(stop, **quantities)
        assert failed.value.code == -2013
        rows[ORDER] = child
        result = await book.read_execution(stop, **quantities)
    assert calls == [ALGO, ORDER, ALGO, ORDER, TRADES]
    assert result.order_id == "654"


@pytest.mark.parametrize(
    "path,field,value",
    [
        (ALGO, "algoStatus", "TRIGGERED"),
        (ALGO, "actualOrderId", ""),
        (ALGO, "triggerPrice", "94.9"),
        (ALGO, "actualQty", "0.01"),
        (ORDER, "status", "PARTIALLY_FILLED"),
        (ORDER, "reduceOnly", "false"),
        (ORDER, "orderId", 123),
        (ORDER, "side", "BUY"),
        (ORDER, "positionSide", "LONG"),
        (ORDER, "avgPrice", "92.41"),
        (ORDER, "cumQuote", "9.23"),
        (ORDER, "executedQty", "NaN"),
        (ORDER, "executedQty", "0.11"),
        (TRADES, "orderId", 123),
        (TRADES, "id", 112),
        (TRADES, "qty", "0.02"),
        (TRADES, "commission", None),
        (TRADES, "realizedPnl", "NaN"),
    ],
)
async def test_conflicting_or_incomplete_readback_is_blocked(path, field, value):
    stop = Stop(SYMBOL, "SELL", "94", "bdsl-fixture")
    rows = fixture(stop)
    target = rows[path] if path != TRADES else rows[path][0]
    target[field] = value
    calls = []
    async with mock_client(rows, calls) as client:
        with pytest.raises(ProtectionBlocked):
            await TestnetStopBook(client).read_execution(
                stop, position_before=Decimal(".1"), account_position=Decimal(0), position_readback=Decimal(0)
            )
    assert calls[-1] == {"actualQty": ORDER, "cumQuote": TRADES, "avgPrice": TRADES}.get(field, path)


@pytest.mark.parametrize("bad_read", ["disagreement", "position_delta", "truncated", "no_fills"])
async def test_positions_and_complete_fill_page_required(bad_read):
    stop = Stop(SYMBOL, "SELL", "94", "bdsl-fixture")
    rows = fixture(stop)
    if bad_read == "truncated":
        rows[TRADES] = [rows[TRADES][0] | {"id": i} for i in range(1000)]
    elif bad_read == "no_fills":
        rows[TRADES] = []
    actual = Decimal(".02") if bad_read == "position_delta" else Decimal(0)
    readback = Decimal(".02") if bad_read == "disagreement" else actual
    calls = []
    async with mock_client(rows, calls) as client:
        with pytest.raises(ProtectionBlocked):
            await TestnetStopBook(client).read_execution(
                stop, position_before=Decimal(".1"), account_position=actual, position_readback=readback
            )
    if bad_read == "disagreement":
        assert calls == []
    elif bad_read == "position_delta":
        assert calls == [ALGO, ORDER]
    else:
        assert calls == [ALGO, ORDER, TRADES]


async def test_mainnet_stop_checks_approval_again_before_transport_retry(tmp_path):
    profile = tmp_path / "live.mainnet.yaml"
    signoff = tmp_path / "fixture-signoff"
    signoff.write_text(f"profile: {profile}\n")
    attempts = []

    def approve():
        if attempts:
            raise GuardError("approval changed after connection failure")

    def connect(request):
        attempts.append(request.url.path)
        raise httpx.ConnectError("fixture connection failed before send", request=request)

    release = MainnetRelease(str(profile), "mainnet-fixture", True, signoff, write_check=approve)
    host = "https://fapi.binance.com"
    guard = WriteGuard(host, mainnet=release)
    async with aclosing(
        BinanceRestClient(
            host,
            "fixture",
            "fixture",
            guard=guard,
            transport=httpx.MockTransport(connect),
            max_retries=1,
        )
    ) as client:
        book = MainnetStopBook(client, approve, approve)
        with pytest.raises(GuardError, match="approval changed"):
            await book.create(Stop(SYMBOL, "SELL", "94", "bdsl-fixture"))
    assert attempts == [ALGO]


@pytest.mark.parametrize("fault", ["missing", "duplicate", "wrong_coin", "swap", "truncated", "totals", "wrong_side"])
async def test_protective_income_per_trade_and_currency(fault):
    stop = Stop(SYMBOL, "SELL", "94", "bdsl-fixture")
    async with mock_client(fixture(stop), []) as client:
        result = await TestnetStopBook(client).read_execution(
            stop, position_before=Decimal(".1"), account_position=Decimal(0), position_readback=Decimal(0)
        )
    native = {
        "fill_income": result.fill_income,
        "trade_ids": list(result.trade_ids),
        "commissions": {"USDT": ".002", "BNB": ".001"},
        "realized_pnl_usdt": "-.76",
    }
    trade = {"symbol": SYMBOL, "protective_exit": True, "reduce_only": True, "native_execution": native}
    rows = []
    for item in fixture(stop)[TRADES]:
        row = {"symbol": SYMBOL, "tradeId": str(item["id"])}
        rows.extend(
            [
                row
                | {"incomeType": "REALIZED_PNL", "income": item["realizedPnl"], "asset": "USDT", "tranId": item["id"]},
                row
                | {
                    "incomeType": "COMMISSION",
                    "income": str(-Decimal(item["commission"])),
                    "asset": item["commissionAsset"],
                    "tranId": item["id"],
                },
            ]
        )
    rows.append(rows[0] | {"symbol": "ETHUSDT"})
    assert verify_native_income(trade, rows)["income_rows"] == 4
    if fault == "missing":
        rows.pop(0)
    elif fault == "duplicate":
        rows.append(rows[0])
    elif fault == "wrong_coin":
        rows[1]["asset"] = "USDT"
    elif fault == "swap":
        rows[0]["income"], rows[2]["income"] = rows[2]["income"], rows[0]["income"]
    elif fault == "truncated":
        rows.extend([rows[-1]] * (1000 - len(rows)))
    elif fault == "totals":
        native["realized_pnl_usdt"] = "-.75"
    else:
        rows[3]["income"] = ".002"
    with pytest.raises(ProtectionBlocked):
        verify_native_income(trade, rows)
