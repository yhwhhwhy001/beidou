"""No real hosts, secrets, messages or orders. All HTTP goes through MockTransport."""

import json
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace
from urllib.parse import parse_qsl

import httpx
import pytest

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_live.alerts import WebhookAlerts
from beidou_live.deadman import mainnet_watch_problems
from beidou_live.engine import CONTINUOUS_PAPER_GATE, LiveEngine
from beidou_live.paper import PaperVenue, paper_wallet_check
from beidou_live.state import StateStore
from beidou_shared.types import InstrumentRules, Position, VenueError
from scripts.demo_parity import Archive, configuration
from scripts.protected_replay import LocalBook
from scripts.protection import Protection, ProtectionBlocked, plan_stop
from scripts.stop_book import TestnetStopBook
from tests.fakes.fake_venue import FakeVenue
from tests.live.fakes import FakeClock

S = "BNBUSDT"
DEMO = "https://demo-fapi.binance.com"
RULE = InstrumentRules(S, D("0.1"), D("0.01"), D("0.01"), D("5"))
POS = Position(S, 0.1, 100, 100)
Q = {S: D("0.1")}


def plan(p=POS):
    return plan_stop(p, RULE, "entry1", D("0.01234"), units=D("6"), distance_cap=D("0.2"))


@pytest.mark.parametrize("sign,side,price", [(1, "SELL", "92.6"), (-1, "BUY", "107.4")])
def test_stop_trigger(sign, side, price):
    stop = plan(replace(POS, qty=sign * 0.1))
    assert stop.side == side and stop.trigger == price
    assert stop.params()["closePosition"] == "true"
    assert "quantity" not in stop.params() and "reduceOnly" not in stop.params()


@pytest.mark.parametrize(
    "field,value",
    [("qty", 0), ("qty", float("nan")), ("entry_price", 0), ("mark_price", 90), ("liquidation_price", 93)],
)
def test_invalid_prices_or_size(field, value):
    with pytest.raises(ProtectionBlocked):
        plan(replace(POS, **{field: value}))


async def test_stop_transport_create_resize_restart_cleanup(tmp_path):
    calls = []
    book = []

    def handle(req):
        if req.method == "GET":
            assert req.url.path == "/fapi/v1/openAlgoOrders"
            return httpx.Response(200, json=book)
        assert req.url.path == "/fapi/v1/algoOrder"
        calls.append(req.method)
        if req.method == "POST":
            fields = dict(parse_qsl(req.content.decode()))
            assert all(fields[k] == v for k, v in plan().params().items())
            book.append(plan().params() | {"triggerPrice": "92.6000", "orderType": "STOP_MARKET", "algoStatus": "NEW"})
        else:
            assert req.url.params["clientAlgoId"] == plan().client_id
            book.clear()
        return httpx.Response(200, json={})

    client = BinanceRestClient(DEMO, "fixture", "fixture", transport=httpx.MockTransport(handle))
    try:
        journal = tmp_path / "journal.json"
        p = Protection(journal, TestnetStopBook(client))
        await p.after_fill(S, {S: POS}, Q, plan())
        p = Protection(journal, TestnetStopBook(client))
        await p.after_fill(S, {S: replace(POS, qty=0.04)}, {S: D(".04")})
        assert calls == ["POST"]
        await p.after_fill(S, {}, {})
        assert calls == ["POST", "DELETE"] and await p.verify({}, {}) == {}
    finally:
        await client.aclose()


@pytest.mark.parametrize("written", [False, True])
async def test_power_loss_after_intent(tmp_path, written):
    class Crash(LocalBook):
        async def create(self, s):
            if written:
                await super().create(s)
            raise TimeoutError

    book = Crash(tmp_path / "orders")
    p = Protection(tmp_path / "journal", book)
    with pytest.raises(TimeoutError):
        await p.after_fill(S, {S: POS}, Q, plan())
    again = Protection(tmp_path / "journal", book)
    with pytest.raises(ProtectionBlocked):
        await again.after_fill(S, {S: POS}, Q, plan())
    if written:
        assert await again.verify({S: POS}, Q) == {S: plan()}
    else:
        with pytest.raises(ProtectionBlocked):
            await again.verify({S: POS}, Q)
    assert len(await book.read()) == int(written)


async def test_foreign_and_missing_cover_never_cancel(tmp_path):
    b = LocalBook(tmp_path / "orders")
    p = Protection(tmp_path / "journal", b)
    await b.create(plan())
    with pytest.raises(ProtectionBlocked):
        await p.after_fill(S, {}, {})
    assert len(await b.read()) == 1
    await b.cancel(plan())
    await p.after_fill(S, {S: POS}, Q, plan())
    for qty in [-0.1, 0.5]:
        with pytest.raises(ProtectionBlocked):
            await p.verify({S: replace(POS, qty=qty)}, Q)
    await b.cancel(plan())
    with pytest.raises(ProtectionBlocked):
        await p.verify({S: POS}, Q)
    with pytest.raises(ProtectionBlocked):
        await p.after_fill(S, {S: POS}, Q, plan())
    assert await b.read() == []


async def test_weight_blocks_entry_but_preserves_close_and_reads(monkeypatch):
    calls = []

    def handle(r):
        calls.append(r.method)
        return httpx.Response(200, json={}, headers={"x-mbx-used-weight-1m": "2391"})

    client = BinanceRestClient(DEMO, "fixture", "fixture", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(client, "_guard", SimpleNamespace(mainnet=True, authorize=lambda *a: None))
    monkeypatch.setattr(client, "_timestamp_ms", lambda: 60000)
    try:
        assert not client.entry_capacity()
        client._read_rate_headers(httpx.Headers({"x-mbx-used-weight-1m": "1580"}))
        assert client.entry_capacity(1) and not client.entry_capacity(6)
        await client.get("/fapi/v2/account")
        with pytest.raises(VenueError, match="deferred"):
            await client.post("/fapi/v1/order", {"symbol": S})
        await client.post("/fapi/v1/order", {"symbol": S, "reduceOnly": "true"})
        await client.post("/fapi/v1/algoOrder", plan().params())
        assert calls == ["GET", "POST", "POST"]
        monkeypatch.setattr(client, "_timestamp_ms", lambda: 120000)
        assert not client.entry_capacity()
        client._read_rate_headers(httpx.Headers({"x-mbx-used-weight-1m": "1"}))
        assert client.entry_capacity(6)
    finally:
        await client.aclose()


async def test_local_alert_failover():
    calls = []

    def handle(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            raise httpx.ConnectError("offline", request=req)
        return httpx.Response(200, json={"code": 0})

    alerts = WebhookAlerts(
        "https://main.invalid/a", secondary_url="https://backup.invalid/b", transport=httpx.MockTransport(handle)
    )
    assert await alerts.send("北斗：本地故障演练")
    assert calls == ["main.invalid", "backup.invalid"]
    assert len(mainnet_watch_problems(alerts.urls[:1], "")) == 2
    assert mainnet_watch_problems(alerts.urls, "https://main.invalid/c")
    assert not mainnet_watch_problems(alerts.urls, "https://external.invalid/c")


def test_separate_funding_watermark(tmp_path):
    wallet = tmp_path / "wallet"
    row = {"time": 95, "incomeType": "FUNDING_FEE", "income": 0.003, "tranId": "abc"}

    def save():
        wallet.write_text(json.dumps({"income": [row], "balance": 1.003, "initial_balance": 1}))

    save()
    assert paper_wallet_check(wallet, [], 100)
    assert not paper_wallet_check(wallet, [], 100, funding_watermark=90)
    assert paper_wallet_check(wallet, [], 100, funding_watermark=95)
    credited = [{"total": 0.003, "venue_income_ids": [json.dumps(["abc"])]}]
    assert paper_wallet_check(wallet, credited, 100, funding_watermark=90)
    assert not paper_wallet_check(wallet, credited, 100, funding_watermark=95)
    row["incomeType"] = "COMMISSION"
    save()
    assert paper_wallet_check(wallet, [], 100, funding_watermark=90)


async def test_profit_freeze_survives_restart(tmp_path, monkeypatch):
    capital = D("166.50")
    monkeypatch.setenv(CONTINUOUS_PAPER_GATE.cap_env, str(capital + 10))
    model, cfg = configuration([S], tmp_path, capital, research_vol=0.35)
    clock = FakeClock(1794963659000)

    def build(venue):
        return LiveEngine(
            cfg, model=model, market=Archive.__new__(Archive), venue=venue, clock=clock, store=StateStore(tmp_path)
        )

    with pytest.raises(ValueError):
        build(FakeVenue())
    v = PaperVenue(rules={S: RULE}, balance=float(capital), now_ms=clock.now_ms)
    v.mark({S: 100})
    engine = build(v)
    await engine.startup()
    assert engine._mainnet_pilot_reason(float(capital + 10)) is None
    v.balance = float(capital + 11)
    assert engine._mainnet_pilot_reason(v.balance) == "PAPER_PROFIT_CAP_FREEZE"
    new = build(v)

    async def forbid(*args):
        pytest.fail("must not write leverage while frozen")

    monkeypatch.setattr(v, "set_leverage", forbid)
    await new.startup()
    assert new._mainnet_pilot_reason(float(capital + 3)) == "PAPER_PROFIT_CAP_FREEZE"
    assert not new.state.mainnet_pilot_stop and not v.orders
