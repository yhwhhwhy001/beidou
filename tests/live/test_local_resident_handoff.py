import json
import runpy
from pathlib import Path

import pytest


def read_module():
    return runpy.run_path(str(Path(__file__).resolve().parents[2] / "deploy/resident_recovery.py"))


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "flat",
        "duplicate",
        "missing",
        "conditional",
        "wrong_qty",
        "partial",
        "unknown",
        "transfer",
        "leverage",
        "intent",
        "cash",
        "wrong_side",
        "wrong_trigger",
        "order",
        "stale",
        "gap",
    ],
)
def test_review(fault):
    mod = read_module()
    s = {"symbol": "TEST", "client_id": "test", "trigger": "8", "side": "SELL"}
    state = {
        "mainnet_order_intent": {},
        "leverage_set": {"TEST": 3},
        "mainnet_pilot_principal": "100",
        "day_start_equity": 100,
        "leverage_changes_used": 1,
    }
    pos = {"symbol": "TEST", "positionAmt": "2", "positionSide": "BOTH", "markPrice": "10", "liquidationPrice": "1"}
    a = {"positions": [pos], "totalWalletBalance": "100", "canTrade": True}
    order = {
        "symbol": "TEST",
        "clientAlgoId": "test",
        "triggerPrice": "8",
        "side": "SELL",
        "positionSide": "BOTH",
        "workingType": "MARK_PRICE",
        "algoStatus": "NEW",
        "orderType": "STOP_MARKET",
        "closePosition": True,
        "priceProtect": False,
    }
    ledger = [
        {
            "symbol": "TEST",
            "order_id": "1",
            "client_order_id": "t1",
            "executed_qty": "2",
            "status": "FILLED",
            "side": "BUY",
        }
    ]
    fills = [{"symbol": "TEST", "orderId": 1, "qty": "2", "side": "BUY", "id": 1}]
    rec = {"state": state, "book": {"before": [s], "after": [s]}, "trades": ledger}
    raw = {
        "before": a,
        "after": a,
        "positions": [pos],
        "ordinary": [],
        "conditional": [order],
        "leverage": [{"symbol": "TEST", "leverage": 3, "marginType": "CROSSED"}],
        "fills": fills,
        "income": [],
        "single": True,
    }
    if fault == "flat":
        a.update(positions=[])
        rec.update(book={"before": [], "after": []}, trades=[])
        raw.update(positions=[], conditional=[], fills=[])
    if fault == "duplicate":
        fills.append(fills[0])
    if fault == "missing":
        raw.update(conditional=[])
    if fault == "conditional":
        raw["conditional"].append(order)
    if fault == "wrong_qty":
        fills[0]["qty"] = "1"
    if fault == "partial":
        ledger[0]["status"] = "PARTIAL"
    if fault == "unknown":
        fills[0]["orderId"] = 9
    if fault == "transfer":
        raw["income"] = [{"asset": "USDT", "incomeType": "TRANSFER", "income": "0"}]
    if fault == "leverage":
        raw["leverage"][0]["leverage"] = 4
    if fault == "intent":
        state["mainnet_order_intent"] = {"pending": 1}
    if fault == "cash":
        a["totalWalletBalance"] = "99"
    if fault == "wrong_side":
        order["side"] = "BUY"
    if fault == "wrong_trigger":
        order["triggerPrice"] = "9"
    if fault == "order":
        raw["ordinary"] = [{}]
    if fault == "stale":
        raw["after"] = dict(a, positions=[])
    if fault == "gap":
        rec["book"]["before"] = []
    result = mod["compare"](rec, raw)
    assert result["requires_human"] is True
    assert result["matched"] is (fault in ("none", "flat"))
    assert "test" not in json.dumps(result)


@pytest.mark.parametrize("mode", ["good", "write_permission", "throttle", "invalid_mode", "truncated"])
def test_get_only_scope(mode):
    import httpx

    m = read_module()
    routes = []

    def mock(req):
        assert req.method == "GET"
        p = req.url.path
        routes.append(p)
        if p.endswith("/time"):
            return httpx.Response(200, json={"serverTime": 100000})
        assert req.headers["X-MBX-APIKEY"] == "read-fixture"
        if p.endswith("apiRestrictions"):
            return httpx.Response(
                200,
                json={
                    **dict.fromkeys(m["WRITE_FLAGS"], False),
                    "enableReading": True,
                    "ipRestrict": True,
                    "enableFutures": mode == "write_permission",
                },
            )
        if p.endswith("/dual"):
            return httpx.Response(200, json={"dualSidePosition": mode == "invalid_mode"})
        if p.endswith("/multiAssetsMargin"):
            return httpx.Response(200, json={"multiAssetsMargin": False})
        if mode == "throttle":
            return httpx.Response(429, json={"code": -1003})
        if mode == "truncated" and p.endswith("/income"):
            return httpx.Response(200, json=[{"time": 99999}] * 1000)
        if p.endswith("/account"):
            return httpx.Response(200, json={"positions": [], "totalWalletBalance": "100", "canTrade": True})
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        r = m["Reader"](client, "read-fixture", "fixture-only")
        if mode in ("write_permission", "throttle", "truncated"):
            with pytest.raises(m["AuditError"]):
                m["snapshot"](r, {"mainnet_pilot_started_ms": 10000})
            if mode == "write_permission":
                assert all(p.startswith(("/api", "/sapi")) for p in routes)
            if mode == "throttle":
                assert routes.count("/fapi/v2/account") == 1
        else:
            data = m["snapshot"](r, {"mainnet_pilot_started_ms": 10000})
            assert data["single"] is (mode == "good")
            assert routes.count("/fapi/v2/account") == 2


def test_malformed_terminal_record_is_unverified():
    m = read_module()
    state = {
        "mainnet_order_intent": {},
        "leverage_set": {},
        "mainnet_pilot_principal": "100",
        "day_start_equity": 100,
        "leverage_changes_used": 1,
    }
    a = {"positions": [], "totalWalletBalance": "100", "canTrade": True}
    rec = {
        "state": state,
        "book": {"before": [], "after": []},
        "trades": [
            {
                "symbol": "X",
                "client_order_id": "a",
                "executed_qty": "0",
                "status": "CANCELED",
                "venue_status": "NEW",
                "side": "BUY",
                "order_id": 1,
            }
        ],
    }
    raw = {
        "before": a,
        "after": a,
        "positions": [],
        "ordinary": [],
        "conditional": [],
        "leverage": [],
        "fills": [],
        "income": [],
        "single": True,
    }
    assert not m["compare"](rec, raw)["matched"]
