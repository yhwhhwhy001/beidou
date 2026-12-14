from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from beidou_live.paper import PaperVenue
from beidou_live.rebalancer import flatten_orders
from beidou_shared.types import OrderRequest, Side, VenueError
from tests.fakes.fake_venue import DEFAULT_RULES


async def test_paper_venue_fills_marks_and_persists(tmp_path: Path) -> None:
    venue = PaperVenue(rules=DEFAULT_RULES, balance=1_000.0, state_path=tmp_path / "paper.json")
    venue.mark({"ETHUSDT": 2_000.0})
    ack = await venue.place_order(OrderRequest("ETHUSDT", Side.BUY, Decimal("0.05"), "bd-1-ETHUSDT"))
    assert ack.status == "FILLED" and ack.avg_price == 2_000.0
    venue.mark({"ETHUSDT": 2_100.0})
    account = await venue.account()
    assert account.positions["ETHUSDT"].unrealized_pnl == pytest.approx(5.0)
    with pytest.raises(VenueError):
        await venue.place_order(OrderRequest("ETHUSDT", Side.BUY, Decimal("0.05"), "bd-1-ETHUSDT"))
    reloaded = PaperVenue(rules=DEFAULT_RULES, state_path=tmp_path / "paper.json")
    assert reloaded.qty["ETHUSDT"] == pytest.approx(0.05)
    assert await reloaded.query_order("ETHUSDT", "bd-1-ETHUSDT") is not None
    close = await reloaded.place_order(
        OrderRequest("ETHUSDT", Side.SELL, Decimal("0.05"), "bd-2-ETHUSDT", reduce_only=True)
    )
    assert close.status == "FILLED" and reloaded.qty.get("ETHUSDT", 0.0) == 0.0
    income = await reloaded.income(0, 10**15)
    assert any(row["incomeType"] == "REALIZED_PNL" for row in income)


async def test_paper_partial_reduction_keeps_exact_flatten_quantity() -> None:
    venue = PaperVenue(rules=DEFAULT_RULES)
    venue.mark({"ETHUSDT": 2_000.0})
    await venue.place_order(OrderRequest("ETHUSDT", Side.SELL, Decimal("0.58"), "open-short"))
    await venue.place_order(OrderRequest("ETHUSDT", Side.BUY, Decimal("0.24"), "reduce-short", reduce_only=True))
    (order,) = flatten_orders(await venue.positions(), DEFAULT_RULES, 1)
    assert order.quantity == Decimal("0.34")
    ack = await venue.place_order(
        OrderRequest(order.symbol, order.side, order.quantity, "close-short", reduce_only=True)
    )
    assert ack.executed_qty == Decimal("0.34")
    assert not await venue.positions()


async def test_paper_reloads_legacy_roundoff_without_changing_genuine_off_step_qty(tmp_path: Path) -> None:
    path = tmp_path / "paper.json"
    payload = {"qty": {"ETHUSDT": -0.33999999999999997, "BNBUSDT": 0.052}, "entry": {"ETHUSDT": 2_000, "BNBUSDT": 600}}
    path.write_text(json.dumps(payload))
    venue = PaperVenue(rules=DEFAULT_RULES, state_path=path)
    assert (await venue.positions())["ETHUSDT"].qty == -0.34
    assert (await venue.positions())["BNBUSDT"].qty == 0.052
    venue.mark({"ETHUSDT": 2_000.0})
    ack = await venue.place_order(OrderRequest("ETHUSDT", Side.BUY, Decimal("0.34"), "resume-close", reduce_only=True))
    assert ack.executed_qty == Decimal("0.34")
    assert set(await venue.positions()) == {"BNBUSDT"}


async def test_paper_income_is_replayable_after_a_close_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "paper.json"
    venue = PaperVenue(rules=DEFAULT_RULES, state_path=path, now_ms=lambda: 10)
    venue.mark({"ETHUSDT": 2_000.0})
    await venue.place_order(OrderRequest("ETHUSDT", Side.SELL, Decimal("0.05"), "open"))
    venue.mark({"ETHUSDT": 2_100.0})
    await venue.place_order(OrderRequest("ETHUSDT", Side.BUY, Decimal("0.05"), "close", reduce_only=True))
    restarted = PaperVenue(rules=DEFAULT_RULES, state_path=path)
    rows = await restarted.income(0, 20)
    assert len(rows) == 3
    assert len({row["tranId"] for row in rows}) == 3
    assert sum(row["income"] for row in rows) == pytest.approx((await restarted.account()).wallet_balance - 10_000)
    assert rows == await restarted.income(0, 20)
    assert not await restarted.income(10, 20)


async def test_paper_same_millisecond_fill_is_new_income_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "paper.json"
    venue = PaperVenue(rules=DEFAULT_RULES, state_path=path, now_ms=lambda: 10)
    assert await venue.income(0, 10) == []
    venue.mark({"ETHUSDT": 2_000.0})
    await venue.place_order(OrderRequest("ETHUSDT", Side.SELL, Decimal("0.05"), "after-read"))
    restarted = PaperVenue(rules=DEFAULT_RULES, state_path=path, now_ms=lambda: 11)
    assert [(row["time"], row["income"]) for row in await restarted.income(10, 11)] == [(11, -0.05)]
    assert not await restarted.income(11, 12)


async def test_paper_save_failure_cannot_report_an_unpersisted_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paper.json"
    venue = PaperVenue(rules=DEFAULT_RULES, state_path=path)
    venue.mark({"ETHUSDT": 2_000.0})
    venue.save()
    original = path.read_bytes()
    request = OrderRequest("ETHUSDT", Side.SELL, Decimal("0.05"), "retry-safe")

    def fail_save() -> None:
        raise OSError("wallet write failed")

    with monkeypatch.context() as patch:
        patch.setattr(venue, "save", fail_save)
        with pytest.raises(OSError, match="wallet write failed"):
            await venue.place_order(request)
        assert await venue.query_order("ETHUSDT", request.client_order_id) is None
        assert await venue.positions() == {}
        assert venue.income_log == []
        assert venue.balance == venue.initial_balance
        assert path.read_bytes() == original
    assert (await venue.place_order(request)).order_id == "1"
