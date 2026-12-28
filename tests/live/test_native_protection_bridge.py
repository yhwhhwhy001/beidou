"""Exercise the trading loop and conditional REST contract together, with no network."""

from dataclasses import replace
from decimal import Decimal
from urllib.parse import parse_qsl

import httpx
import pytest

from beidou_live.engine import CONTINUOUS_PAPER_GATE
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.paper import PaperVenue
from beidou_live.rebalancer import PlannedOrder
from beidou_live.state import StateStore
from beidou_shared.types import InstrumentRules, OrderAck, OrderRequest, Position, Side
from scripts.demo_parity import Archive, configuration
from scripts.protected_replay import ProtectedReplay
from tests.live.fakes import FakeClock

CAPITAL = Decimal("166.75")
SYMBOLS = ("BNBUSDT", "ETHUSDT")
RULES = {s: InstrumentRules(s, Decimal(".1"), Decimal(".01"), Decimal(".01"), Decimal(5)) for s in SYMBOLS}


class ConditionalFixture:
    def __init__(self, host="demo-fapi.binance.com"):
        self.host = host
        self.open = {}
        self.parents = {}
        self.children = {}
        self.trades = {}
        self.mutations = []
        self.lost_create = None
        self.lost_cancel = False

    def handle(self, request):
        assert request.url.host == self.host
        path, method = request.url.path, request.method
        if method == "POST":
            assert path == "/fapi/v1/algoOrder"
            params = dict(parse_qsl(request.content.decode()))
            key = params["clientAlgoId"]
            self.mutations.append((method, key))
            assert key not in self.open
            if self.lost_create != "before":
                row = params | {"orderType": "STOP_MARKET", "algoStatus": "NEW"}
                self.open[key] = row
                self.parents[key] = row
            if self.lost_create:
                return httpx.Response(408, json={"code": -1007, "msg": "Unknown order outcome"})
            return httpx.Response(200, json=row)
        if method == "DELETE":
            assert path == "/fapi/v1/algoOrder"
            key = request.url.params["clientAlgoId"]
            self.mutations.append((method, key))
            row = self.open.pop(key)
            if self.lost_cancel:
                return httpx.Response(408, json={"code": -1007, "msg": "Unknown cancel outcome"})
            return httpx.Response(200, json=row)
        assert method == "GET" and "signature" in request.url.params
        if path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(200, json=list(self.open.values()))
        if path == "/fapi/v1/algoOrder":
            row = self.parents.get(request.url.params["clientAlgoId"])
            return httpx.Response(200, json=row) if row else httpx.Response(400, json={"code": -2013})
        key = request.url.params["symbol"], request.url.params["orderId"]
        if path == "/fapi/v1/order":
            return httpx.Response(200, json=self.children[key])
        assert path == "/fapi/v1/userTrades"
        return httpx.Response(200, json=self.trades[key])

    async def trigger(self, venue, stop, *, quantity=Decimal(".1"), status="FILLED", gap=Decimal(2)):
        parent = self.open.pop(stop.client_id)
        side = Side(stop.side)
        price = Decimal(stop.trigger) + gap * side.sign
        previous = (await venue.positions())[stop.symbol]
        venue.mark({stop.symbol: float(price)})
        ack = await venue.place_order(
            OrderRequest(stop.symbol, side, quantity, "venue-child-" + stop.symbol, reduce_only=True)
        )
        key = stop.symbol, ack.order_id
        self.parents[stop.client_id] = parent | {
            "algoStatus": "FINISHED",
            "actualOrderId": ack.order_id,
            "actualQty": str(ack.executed_qty),
        }
        fields = {"orderId": int(ack.order_id), "symbol": stop.symbol, "side": side.value, "positionSide": "BOTH"}
        self.children[key] = fields | {
            "clientOrderId": ack.client_order_id,
            "status": status,
            "type": "MARKET",
            "reduceOnly": True,
            "avgPrice": str(price),
            "executedQty": str(ack.executed_qty),
        }
        self.trades[key] = [
            fields
            | {
                "id": int(ack.order_id) + 1000,
                "qty": str(ack.executed_qty),
                "price": str(price),
                "commissionAsset": "USDT",
                "commission": str(ack.executed_qty * price * Decimal(".0005")),
                "realizedPnl": str((price - Decimal(str(previous.entry_price))) * ack.executed_qty * -side.sign),
            }
        ]
        return key


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    clock = FakeClock(1794963659000)
    monkeypatch.setenv(CONTINUOUS_PAPER_GATE.cap_env, str(CAPITAL + 10))
    model, cfg = configuration(SYMBOLS, tmp_path, CAPITAL, research_vol=0.35)
    server = ConditionalFixture()
    engines = []

    def build():
        venue = PaperVenue(
            rules=RULES,
            balance=float(CAPITAL),
            fee_rate=0.0005,
            state_path=tmp_path / "venue.json",
            now_ms=clock.now_ms,
        )
        if not venue.prices:
            venue.mark(dict.fromkeys(SYMBOLS, 100))
        engine = ProtectedReplay(
            cfg,
            model=model,
            market=Archive.__new__(Archive),
            venue=venue,
            clock=clock,
            store=StateStore(tmp_path),
            native_transport=httpx.MockTransport(server.handle),
        )
        engines.append(engine)
        return venue, engine

    yield clock, server, build
    for engine in engines:
        await engine.close_protection_transport()


async def submit(engine, clock, symbol, side, *, reduce_only=False, held=0.0, size=".1", ticket="entry"):
    order = PlannedOrder(symbol, side, Decimal(size), reduce_only, ticket + "-" + symbol, 0.1, 0, 10, 100)
    return await engine._submit_mainnet_order(
        order,
        held,
        {"orders": [], "asset_vol": {symbol: 0.5}},
        bar_open_ms=clock.now_ms() - 3600000,
        decision_closes={symbol: 100},
    )


async def test_attaches_stop_after_ordinary_fill_and_cancels_only_after_flat(setup):
    clock, server, build = setup
    venue, paper = build()
    await paper.startup()
    s = SYMBOLS[0]
    assert (await submit(paper, clock, s, Side.BUY)).status == "FILLED"
    (stop,) = await paper.protection.book.read()
    await paper._check_mainnet_open_orders()
    await submit(paper, clock, s, Side.SELL, reduce_only=True, held=0.1, size=".04", ticket="trim")
    assert server.mutations == [("POST", stop.client_id)]
    assert paper.ledger() == {s: Decimal(".06")}
    await submit(paper, clock, s, Side.SELL, reduce_only=True, held=0.06, size=".06", ticket="close")
    assert server.mutations == [("POST", stop.client_id), ("DELETE", stop.client_id)]
    assert await venue.positions() == paper.ledger() == {}
    assert await paper.protection.book.read() == []


@pytest.mark.parametrize("power_cut", [False, True])
async def test_recovers_native_child_with_different_id(setup, monkeypatch, power_cut):
    clock, server, build = setup
    venue, engine = build()
    await engine.startup()
    for s, side in zip(SYMBOLS, (Side.BUY, Side.SELL), strict=True):
        await submit(engine, clock, s, side)
    stops = await engine.protection.book.read()
    keys = [await server.trigger(venue, stop) for stop in stops]

    class PowerCut(BaseException):
        pass

    if power_cut:
        _, interrupted = build()
        append = interrupted.store.append_trade

        def cut(row):
            append(row)
            raise PowerCut

        monkeypatch.setattr(interrupted.store, "append_trade", cut)
        with pytest.raises(PowerCut):
            await interrupted.startup()

    for _ in range(2):
        restored_venue, restored = build()
        await restored.startup()
        assert restored.state.continuous_freeze == "PAPER_STOP_FILLED_FREEZE"
        rows = restored.store.read_jsonl(restored.store.trades_path)
        assert len(rows) == 4
        native = {(row["symbol"], row["order_id"]): row for row in rows if row.get("protective_exit")}
        assert set(native) == set(keys)
        for key in keys:
            got = native[key]["native_execution"]
            trade = server.trades[key][0]
            assert got["trade_ids"] == [trade["id"]]
            assert Decimal(got["realized_pnl_usdt"]) == Decimal(trade["realizedPnl"])
            assert Decimal(got["commissions"]["USDT"]) == Decimal(trade["commission"])
        assert restored.ledger() == await restored_venue.positions() == {}
        assert restored.protection.load() == ({}, {})
    assert server.mutations == [("POST", stop.client_id) for stop in stops]


@pytest.mark.parametrize("fault", ["before", "after"])
async def test_ambiguous_protection_submission_never_retries(setup, fault):
    clock, server, build = setup
    _, engine = build()
    await engine.startup()
    server.lost_create = fault
    s = SYMBOLS[0]
    with pytest.raises(MainnetExecutionBlocked, match="requires reconciliation"):
        await submit(engine, clock, s, Side.BUY)
    assert engine.state.mainnet_pilot_stop == "PAPER_PROTECTION_UNRESOLVED"
    assert engine.config.kill_switch_path.exists()
    _, restart = build()
    if fault == "before":
        with pytest.raises(MainnetExecutionBlocked, match="requires reconciliation"):
            await restart.startup()
    else:
        await restart.startup()
        assert restart.protection.load()[0] == restart.protection.load()[1]
        with pytest.raises(MainnetExecutionBlocked, match="still latched"):
            await submit(restart, clock, s, Side.BUY, held=0.1, ticket="second")
    assert [method for method, _ in server.mutations] == ["POST"]


async def test_conflicting_conditional_order_blocks_normal_loop(setup):
    clock, server, build = setup
    _, engine = build()
    await engine.startup()
    await submit(engine, clock, SYMBOLS[0], Side.BUY)
    own = next(iter(server.open.values()))
    server.open["bdsl-foreign"] = own | {"clientAlgoId": "bdsl-foreign"}
    with pytest.raises(MainnetExecutionBlocked, match="requires reconciliation"):
        await engine._check_mainnet_open_orders()
    assert engine.config.kill_switch_path.exists()
    assert len(server.open) == 2
    assert [method for method, _ in server.mutations] == ["POST"]


@pytest.mark.parametrize("fault", ["ordinary", "account_position"])
async def test_independent_orders_and_account_are_checked_before_submit(setup, monkeypatch, fault):
    clock, server, build = setup
    venue, engine = build()
    await engine.startup()
    if fault == "ordinary":

        async def external_orders():
            return [OrderAck(SYMBOLS[0], "external", "999", Side.BUY, "NEW", Decimal(0), 0)]

        monkeypatch.setattr(venue, "open_orders", external_orders)
        match = "outstanding ordinary"
    else:
        account = await venue.account()

        async def different_account():
            return replace(account, positions={SYMBOLS[0]: Position(SYMBOLS[0], 0.1, 100, 100)})

        monkeypatch.setattr(venue, "account", different_account)
        match = "requires reconciliation"
    with pytest.raises(MainnetExecutionBlocked, match=match):
        await submit(engine, clock, SYMBOLS[0], Side.BUY)
    assert engine.config.kill_switch_path.exists()
    assert not server.mutations and not venue.orders


async def test_after_flat_lost_cancel_is_reconciled_without_repeating_delete(setup):
    clock, server, build = setup
    venue, engine = build()
    await engine.startup()
    await submit(engine, clock, SYMBOLS[0], Side.BUY)
    (stop,) = await engine.protection.book.read()
    server.lost_cancel = True
    with pytest.raises(MainnetExecutionBlocked, match="requires reconciliation"):
        await submit(engine, clock, stop.symbol, Side.SELL, reduce_only=True, held=0.1, ticket="close")
    assert await venue.positions() == {}
    _, restarted = build()
    await restarted.startup()
    assert restarted.protection.load() == ({}, {})
    assert restarted.config.kill_switch_path.exists()
    assert server.mutations == [("POST", stop.client_id), ("DELETE", stop.client_id)]


async def test_terminal_partial_records_actual_fill_and_blocks_uncovered_remainder(setup):
    clock, server, build = setup
    venue, engine = build()
    await engine.startup()
    await submit(engine, clock, SYMBOLS[0], Side.BUY)
    (stop,) = await engine.protection.book.read()
    await server.trigger(venue, stop, quantity=Decimal(".04"), status="EXPIRED")
    for _ in range(2):
        _, restart = build()
        with pytest.raises(MainnetExecutionBlocked, match="requires reconciliation"):
            await restart.startup()
        assert restart.ledger() == {stop.symbol: Decimal(".06")}
        rows = restart.store.read_jsonl(restart.store.trades_path)
        assert len(rows) == 2 and rows[-1]["status"] == "PARTIAL"
        assert restart.config.kill_switch_path.exists()
    assert server.mutations == [("POST", stop.client_id)]
