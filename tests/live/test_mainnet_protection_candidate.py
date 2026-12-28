"""Production-shaped protective workflows, with a mainnet URL and local mock transport."""

import time
from dataclasses import replace
from decimal import Decimal
from urllib.parse import parse_qsl

import httpx
import pytest

from beidou_exchange.guard import GuardError, MainnetRelease
from beidou_live.engine import AccountGate
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.paper import PaperVenue
from beidou_live.protection import ProtectionBlocked
from beidou_live.rebalancer import PlannedOrder
from beidou_live.state import StateStore
from beidou_shared.submission import checked_submission, submission_check
from beidou_shared.types import InstrumentRules, OrderRequest, Side
from scripts.demo_parity import Archive, configuration
from scripts.mainnet_protection_candidate import MainnetProtectionCandidate, ProtectionPolicy
from tests.live.fakes import FakeClock
from tests.live.test_native_protection_bridge import ConditionalFixture

SYMBOL = "XRPUSDT"
CAPITAL = Decimal("166.75")
GATE = AccountGate("fapi.binance.com", "BEIDOU_TEST_MAINNET_PROTECTION_CAP")


class BinanceFixture:
    def __init__(self, venue):
        self.venue = venue
        self.native = ConditionalFixture(host="fapi.binance.com")
        self.ordinary_writes = []
        self.others = []
        self.income = []
        self.entry_window_open = True
        self.reject_stop = False
        self.expire_on_entry = False
        self.approved = True
        self.hedge = False
        self.partial_entry: Decimal | None = None
        self.reject_entry = False

    def approval(self):
        if not self.approved:
            raise GuardError("fixture approval expired")

    async def positions(self):
        return [
            {
                "symbol": p.symbol,
                "positionAmt": str(p.qty),
                "positionSide": "BOTH",
                "entryPrice": str(p.entry_price),
                "markPrice": str(p.mark_price),
                "liquidationPrice": "0",
                "unRealizedProfit": str(p.unrealized_pnl),
                "leverage": p.leverage,
                "isolated": False,
            }
            for p in (await self.venue.positions()).values()
        ]

    @staticmethod
    def serialize(ack):
        return {
            "symbol": ack.symbol,
            "clientOrderId": ack.client_order_id,
            "orderId": int(ack.order_id),
            "side": ack.side.value,
            "status": ack.status,
            "executedQty": str(ack.executed_qty),
            "avgPrice": str(ack.avg_price),
            "reduceOnly": ack.reduce_only,
        }

    async def handle(self, request):
        assert request.url.host == "fapi.binance.com"
        result = await self.respond(request)
        result.headers["x-mbx-used-weight-1m"] = "450"
        return result

    async def respond(self, request):
        method, path = request.method, request.url.path
        if path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": int(time.time() * 1000)})
        if path in ("/fapi/v1/algoOrder", "/fapi/v1/openAlgoOrders", "/fapi/v1/userTrades") or (
            path == "/fapi/v1/order" and "orderId" in request.url.params
        ):
            if path == "/fapi/v1/algoOrder" and method == "POST" and self.reject_stop:
                self.native.mutations.append(("REJECTED_POST", "fixture"))
                return httpx.Response(400, json={"code": -2021, "msg": "Order would immediately trigger"})
            return self.native.handle(request)
        if path == "/fapi/v1/positionSide/dual":
            return httpx.Response(200, json={"dualSidePosition": self.hedge})
        if path == "/fapi/v1/income":
            assert method == "GET" and "signature" in request.url.params
            return httpx.Response(200, json=self.income)
        if path == "/fapi/v1/multiAssetsMargin":
            return httpx.Response(200, json={"multiAssetsMargin": False})
        if path == "/fapi/v1/openOrders":
            return httpx.Response(200, json=self.others)
        if path == "/fapi/v2/positionRisk":
            return httpx.Response(200, json=await self.positions())
        if path == "/fapi/v2/account":
            account = await self.venue.account()
            return httpx.Response(
                200,
                json={
                    "totalWalletBalance": account.wallet_balance,
                    "availableBalance": account.available_balance,
                    "totalMarginBalance": account.equity,
                    "totalInitialMargin": 0,
                    "canTrade": True,
                    "positions": await self.positions(),
                    "assets": [{"asset": "USDT", "marginBalance": account.equity}],
                },
            )
        if path == "/fapi/v1/symbolConfig":
            leverage = (await self.venue.configured_leverage()).get(SYMBOL, 1)
            return httpx.Response(200, json=[{"symbol": SYMBOL, "leverage": leverage, "marginType": "CROSSED"}])
        if path == "/fapi/v1/leverageBracket":
            return httpx.Response(200, json=[{"symbol": SYMBOL, "brackets": [{"initialLeverage": 10}]}])
        if path == "/fapi/v1/leverage":
            data = dict(parse_qsl(request.content.decode()))
            leverage = await self.venue.set_leverage(SYMBOL, int(data["leverage"]))
            return httpx.Response(200, json={"symbol": SYMBOL, "leverage": leverage})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": SYMBOL,
                            "quoteAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                            "filters": [
                                {"filterType": "PRICE_FILTER", "tickSize": ".001"},
                                {"filterType": "LOT_SIZE", "stepSize": ".1", "minQty": ".1"},
                                {"filterType": "MARKET_LOT_SIZE", "stepSize": ".1", "minQty": ".1", "maxQty": "10000"},
                                {"filterType": "MIN_NOTIONAL", "notional": "5"},
                            ],
                        }
                    ],
                },
            )
        if path == "/fapi/v1/premiumIndex":
            return httpx.Response(200, json=[{"symbol": SYMBOL, "markPrice": str(self.venue.prices[SYMBOL])}])
        assert path == "/fapi/v1/order"
        if method == "GET":
            ack = await self.venue.query_order(SYMBOL, request.url.params["origClientOrderId"])
            return httpx.Response(200, json=self.serialize(ack)) if ack else httpx.Response(400, json={"code": -2013})
        assert method == "POST"
        data = dict(parse_qsl(request.content.decode()))
        order = OrderRequest(
            SYMBOL,
            Side(data["side"]),
            Decimal(data["quantity"]),
            data["newClientOrderId"],
            reduce_only=data.get("reduceOnly") == "true",
        )
        self.ordinary_writes.append(order)
        if self.reject_entry and not order.reduce_only:
            return httpx.Response(400, json={"code": -4164, "msg": "Order is below the minimum"})
        if self.partial_entry is not None and not order.reduce_only:
            ack = await self.venue.place_order(replace(order, quantity=self.partial_entry))
            ack = replace(ack, status="EXPIRED")
            self.venue.orders[ack.client_order_id] = ack
        else:
            ack = await self.venue.place_order(order)
        if not order.reduce_only:
            self.entry_window_open = False
            if self.expire_on_entry:
                self.approved = False
        return httpx.Response(200, json=self.serialize(ack))


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    clock = FakeClock(1794963659000)
    monkeypatch.setenv(GATE.cap_env, str(CAPITAL + 10))
    model, paper_cfg = configuration((SYMBOL,), tmp_path, CAPITAL, research_vol=0.50)
    cfg = replace(
        paper_cfg,
        account_gate=GATE,
        leverage_daily_changes=0,
        universe_refresh=False,
        universe_pinned=True,
        expect_multi_assets=False,
    )
    rule = InstrumentRules(SYMBOL, Decimal(".001"), Decimal(".1"), Decimal(".1"), Decimal(5))
    venue = PaperVenue(rules={SYMBOL: rule}, balance=float(CAPITAL), now_ms=clock.now_ms)
    venue.mark({SYMBOL: 0.75})
    fixture = BinanceFixture(venue)
    sign = tmp_path / "fixture-approval.yaml"
    profile = tmp_path / "live.mainnet.fixture.yaml"
    sign.write_text(f"profile: {profile}\n")
    release = MainnetRelease(str(profile), "mainnet-fixture", True, sign, write_check=fixture.approval)
    engines = []

    def build(policy=None):
        engine = MainnetProtectionCandidate(
            cfg,
            policy=policy or ProtectionPolicy(Decimal(6), Decimal(".2")),
            release=release,
            transport=httpx.MockTransport(fixture.handle),
            store=StateStore(tmp_path),
            model=model,
            market=Archive.__new__(Archive),
            clock=clock,
            record_metrics=False,
        )
        engines.append(engine)
        return engine

    yield fixture, clock, build
    for engine in engines:
        await engine.close_protection_transport()


async def enter(engine, clock, *, ticket="trial-entry"):
    order = PlannedOrder(SYMBOL, Side.BUY, Decimal(8), False, ticket, 0.05, 0, 6, 0.75)
    return await engine._submit_mainnet_order(
        order,
        0.0,
        {"orders": [], "asset_vol": {SYMBOL: 0.5}},
        bar_open_ms=clock.now_ms() - 3600000,
        decision_closes={SYMBOL: 0.75},
    )


async def test_existing_owned_stop_can_restart_and_flatten_with_mainnet_guard(setup):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    assert (await enter(engine, clock)).status == "FILLED"
    (stop,) = await engine.protection.book.read()
    assert await engine.venue.has_open_algo_orders()
    restart = build()
    await restart.startup()
    assert (await restart.flatten())[0].status == "FILLED"
    assert await restart.venue.positions() == {}
    assert not await restart.venue.has_open_algo_orders()
    assert restart.config.kill_switch_path.exists()
    assert [row.reduce_only for row in provider.ordinary_writes] == [False, True]
    assert provider.native.mutations == [("POST", stop.client_id), ("DELETE", stop.client_id)]
    evidence = restart.store.read_jsonl(restart.store.mainnet_handoff_path)
    assert evidence[0]["conditional_orders_open"] is True
    assert evidence[-1]["stage"] == "exit-after" and evidence[-1]["conditional_orders_open"] is False


@pytest.mark.parametrize("fault", ["reject", "expired"])
async def test_open_fill_with_unconfirmed_protection_hands_off_without_resubmission(setup, fault):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    provider.reject_stop = fault == "reject"
    provider.expire_on_entry = fault == "expired"
    with pytest.raises(MainnetExecutionBlocked, match="stop coverage unverified"):
        await enter(engine, clock)
    assert engine.config.kill_switch_path.exists()
    assert len(provider.ordinary_writes) == 1
    assert not provider.native.open
    (handoff,) = engine.store.read_jsonl(engine.store.mainnet_handoff_path)
    assert handoff["stage"] == "native-protection-unverified"
    assert handoff["positions"] == {SYMBOL: 8.0}
    assert handoff["conditional_orders_open"] is False
    assert len(provider.native.mutations) == (1 if fault == "reject" else 0)
    with pytest.raises((MainnetExecutionBlocked, GuardError)):
        await enter(engine, clock, ticket="blocked-entry")
    assert len(provider.ordinary_writes) == 1


async def test_confirmed_order_gets_protection_after_entry_deadline(setup):
    provider, clock, build = setup
    engine = build()
    await engine.startup()

    def entry_deadline():
        if not provider.entry_window_open:
            raise TimeoutError("entry window expired")

    with checked_submission(entry_deadline):
        assert (await enter(engine, clock)).status == "FILLED"
        assert len(provider.native.open) == 1
        assert submission_check.get() is entry_deadline
        with pytest.raises(TimeoutError):
            submission_check.get()()
    assert len(provider.ordinary_writes) == 1


async def test_foreign_stop_blocks_mainnet_start_and_exit(setup):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    await enter(engine, clock)
    own = next(iter(provider.native.open.values()))
    provider.native.open["foreign"] = own | {"clientAlgoId": "foreign"}
    restart = build()
    with pytest.raises(MainnetExecutionBlocked, match="requires reconciliation"):
        await restart.startup()
    with pytest.raises(MainnetExecutionBlocked, match="requires reconciliation"):
        await restart.flatten()
    assert len(provider.ordinary_writes) == 1
    assert len(provider.native.open) == 2
    assert restart.config.kill_switch_path.exists()


@pytest.mark.parametrize("fault", ["definite", "ambiguous"])
async def test_explicit_reduce_recovery_only_for_definite_rejection(setup, fault):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    if fault == "definite":
        provider.reject_stop = True
    else:
        provider.native.lost_create = "before"
    with pytest.raises(MainnetExecutionBlocked, match="stop coverage unverified"):
        await enter(engine, clock)
    assert len(provider.ordinary_writes) == 1
    restarted = build()
    if fault == "definite":
        report = await restarted.reduce_after_confirmed_stop_rejection(SYMBOL)
        assert report.status == "FILLED"
        assert len(provider.ordinary_writes) == 2 and provider.ordinary_writes[-1].reduce_only
        assert await restarted.venue.positions() == {}
        assert restarted.protection.load() == ({}, {})
    else:
        with pytest.raises(MainnetExecutionBlocked, match="no definitive rejection"):
            await restarted.reduce_after_confirmed_stop_rejection(SYMBOL)
        assert len(provider.ordinary_writes) == 1
        assert (await restarted.venue.positions())[SYMBOL].qty == 8.0
    assert restarted.config.kill_switch_path.exists()


async def test_native_trigger_freezes_new_risk_on_mainnet_candidate(setup):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    await enter(engine, clock)
    (stop,) = await engine.protection.book.read()
    child = await provider.native.trigger(provider.venue, stop, quantity=Decimal(8), gap=Decimal(".01"))
    for _ in range(2):
        restarted = build()
        await restarted.startup()
        assert restarted.state.mainnet_pilot_stop == "MAINNET_PROTECTION_TRIGGERED"
        journal = restarted.store.read_jsonl(restarted.store.trades_path)
        assert len(journal) == 2
        assert journal[-1]["order_id"] == child[1] and journal[-1]["protective_exit"]
        assert restarted.config.kill_switch_path.exists()
        assert await restarted.venue.positions() == {}
    assert len(provider.ordinary_writes) == 1


async def test_invalid_ordinary_order_payload_is_fail_closed(setup):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    provider.others = {}
    with pytest.raises(MainnetExecutionBlocked, match="ordinary orders or position mode unverified"):
        await enter(engine, clock)
    assert not provider.ordinary_writes and not provider.native.mutations
    assert engine.config.kill_switch_path.exists()


async def test_restart_above_equity_cap_can_only_use_confirmed_exit(setup):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    await enter(engine, clock)
    provider.venue.balance += 11
    restart = build()
    with pytest.raises(RuntimeError, match=r"above the .* cap"):
        await restart.startup()
    (report,) = await restart.flatten()
    assert report.status == "FILLED"
    assert [order.reduce_only for order in provider.ordinary_writes] == [False, True]
    assert await restart.venue.positions() == {}


async def test_approved_reject_policy_can_reduce_only_the_confirmed_gap(setup):
    provider, clock, build = setup
    engine = build(ProtectionPolicy(Decimal(6), Decimal(".2"), "reduce_known_gap"))
    await engine.startup()
    provider.reject_stop = True
    with pytest.raises(MainnetExecutionBlocked, match="approved reduce-only recovery completed"):
        await enter(engine, clock)
    assert [order.reduce_only for order in provider.ordinary_writes] == [False, True]
    assert await engine.venue.positions() == {}
    assert engine.protection.load() == ({}, {})
    assert engine.config.kill_switch_path.exists()


@pytest.mark.parametrize("case", ["zero_rejection", "verified_partial"])
async def test_resolved_ordinary_nonfull_receipts_keep_accurate_coverage(setup, case):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    if case == "zero_rejection":
        provider.reject_entry = True
        assert (await enter(engine, clock)).status == "REJECTED"
        await engine._check_mainnet_open_orders()
        assert engine.ledger() == {} and not provider.native.open
    else:
        provider.partial_entry = Decimal(7)
        assert (await enter(engine, clock)).status == "PARTIAL"
        await engine._check_mainnet_open_orders()
        assert engine.ledger() == {SYMBOL: Decimal(7)} and len(provider.native.open) == 1


async def test_trigger_income_reaudit_delayed_without_writes_or_release(setup):
    provider, clock, build = setup
    engine = build()
    await engine.startup()
    await enter(engine, clock)
    (stop,) = await engine.protection.book.read()
    key = await provider.native.trigger(provider.venue, stop, quantity=Decimal(8), gap=Decimal(".01"))
    restarted = build()
    await restarted.startup()
    provider.approved = False
    trade = provider.native.trades[key][0]
    mutations = list(provider.native.mutations)
    before = restarted.store.trades_path.read_bytes()
    window = clock.now_ms() - 60000, clock.now_ms()
    with pytest.raises(ProtectionBlocked, match="not yet confirmed"):
        await restarted.audit_protective_income(stop.client_id, *window)
    with pytest.raises(MainnetExecutionBlocked, match="ambiguous"):
        await restarted.audit_protective_income("unknown", *window)
    row = {"symbol": SYMBOL, "tradeId": str(trade["id"]), "asset": "USDT", "time": window[1]}
    provider.income = [
        row | {"incomeType": "COMMISSION", "tranId": 1, "income": str(-Decimal(trade["commission"]))},
        row | {"incomeType": "REALIZED_PNL", "tranId": 2, "income": trade["realizedPnl"]},
    ]
    for _ in range(2):
        result = await restarted.audit_protective_income(stop.client_id, *window)
        assert result["fills"] == 1 and result["income_rows"] == 2
        assert Decimal(result["pnl_usdt"]) == Decimal(trade["realizedPnl"])
        assert Decimal(result["fees"]["USDT"]) == Decimal(trade["commission"])
    assert restarted.store.trades_path.read_bytes() == before
    assert restarted.store.load().mainnet_pilot_stop == "MAINNET_PROTECTION_TRIGGERED"
    assert restarted.config.kill_switch_path.exists()
    assert len(provider.ordinary_writes) == 1 and provider.native.mutations == mutations
