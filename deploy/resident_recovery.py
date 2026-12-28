"""Binance read-only account audit. This client exposes only fixed GET endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import sys
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode

import httpx

SPOT = "https://api.binance.com"
FUTURES = "https://fapi.binance.com"
ENDPOINTS = {
    "permissions": (SPOT, "/sapi/v1/account/apiRestrictions"),
    "identity": (SPOT, "/api/v3/account"),
    "account": (FUTURES, "/fapi/v2/account"),
    "position_mode": (FUTURES, "/fapi/v1/positionSide/dual"),
    "asset_mode": (FUTURES, "/fapi/v1/multiAssetsMargin"),
    "positions": (FUTURES, "/fapi/v2/positionRisk"),
    "ordinary_orders": (FUTURES, "/fapi/v1/openOrders"),
    "conditional_orders": (FUTURES, "/fapi/v1/openAlgoOrders"),
    "symbol_config": (FUTURES, "/fapi/v1/symbolConfig"),
}
WRITE_FLAGS = (
    "enableWithdrawals",
    "enableInternalTransfer",
    "permitsUniversalTransfer",
    "enableFutures",
    "enableSpotAndMarginTrading",
    "enableMargin",
    "enableVanillaOptions",
)
SERVICES = (
    "beidou.binance.mainnet.readonly.api-key",
    "beidou.binance.mainnet.readonly.api-secret",
)


class AuditError(Exception):
    def __init__(self, issue: str, *, status: int | None = None, code: int | None = None) -> None:
        self.public = {"issue": issue, "http_status": status, "binance_code": code}
        super().__init__(issue)


class Reader:
    def __init__(self, client: httpx.Client, key: str, secret: str) -> None:
        self.client = client
        self.key = key
        self._secret = secret.encode()

    def _read(self, url: str, *, signed: bool = False):
        try:
            headers = {"X-MBX-APIKEY": self.key} if signed else {}
            response = self.client.get(url, headers=headers, follow_redirects=False)
        except httpx.RequestError:
            raise AuditError("transport-failed") from None
        if response.status_code in (418, 429):
            raise AuditError("rate_limit", status=response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise AuditError("non-json-response", status=response.status_code) from None
        code = payload.get("code") if isinstance(payload, dict) else None
        if not response.is_success or (type(code) is int and code < 0):
            raise AuditError(
                "request-refused",
                status=response.status_code,
                code=code if type(code) is int else None,
            )
        return payload

    def get(self, name: str):
        base, path = ENDPOINTS[name]
        time_path = "/api/v3/time" if base == SPOT else "/fapi/v1/time"
        for attempt in range(2):
            clock = self._read(base + time_path)
            if not isinstance(clock, dict) or type(clock.get("serverTime")) is not int or clock["serverTime"] <= 200:
                raise AuditError("clock-unreadable")
            values = {"recvWindow": 5_000, "timestamp": clock["serverTime"] - 200}
            if name == "identity":
                values["omitZeroBalances"] = "true"
            query = urlencode(values)
            signature = hmac.new(self._secret, query.encode(), hashlib.sha256).hexdigest()
            try:
                return self._read(f"{base}{path}?{query}&signature={signature}", signed=True)
            except AuditError as error:
                if attempt or error.public["binance_code"] != -1021:
                    raise


def keychain(service: str, *, read_value: bool = False) -> tuple[str, str]:
    args = [
        "/usr/bin/security",
        "find-generic-password",
        "-a",
        Path.home().name,
        "-s",
        service,
    ]
    if read_value:
        args.append("-w")
    try:
        attempt = subprocess.run(args, capture_output=True, text=True, timeout=8, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return "unavailable", ""
    if attempt.returncode == 0:
        value = attempt.stdout.strip() if read_value else ""
        return ("present", value) if value or not read_value else ("unavailable", "")
    state = "absent" if "could not be found" in attempt.stderr.lower() else "unavailable"
    return state, ""


def amount(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise AuditError("invalid-decimal-field") from None
    if not result.is_finite():
        raise AuditError("invalid-decimal-field")
    return result


def as_rows(value) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise AuditError("unexpected-list-schema")
    return value


def flag(payload: dict, name: str) -> bool | None:
    value = payload.get(name)
    return value if type(value) is bool else None


def permission_summary(payload) -> dict:
    if not isinstance(payload, dict):
        raise AuditError("unexpected-permission-schema")
    return {name: flag(payload, name) for name in ("enableReading", "ipRestrict", *WRITE_FLAGS)}


def signed_window(reader, route, start, end):
    if route not in ("income", "userTrades"):
        raise AuditError("unsupported-reconciliation-route")
    now = reader._read(FUTURES + "/fapi/v1/time")["serverTime"]
    query = urlencode({"startTime": start, "endTime": end, "limit": 1000, "recvWindow": 5000, "timestamp": now - 200})
    signature = hmac.new(reader._secret, query.encode(), hashlib.sha256).hexdigest()
    rows = as_rows(reader._read(f"{FUTURES}/fapi/v1/{route}?{query}&signature={signature}", signed=True))
    if len(rows) >= 1000 or any(not start <= int(row["time"]) <= end for row in rows):
        raise AuditError("reconciliation-window-incomplete")
    return rows


def quantities(rows):
    held = {}
    for row in as_rows(rows):
        size = amount(row["positionAmt"])
        if not size:
            continue
        symbol = row["symbol"]
        if symbol in held or row["positionSide"] != "BOTH":
            raise AuditError("position-mode")
        held[symbol] = size
    return held


def compare(rec, raw):
    state = rec["state"]
    book = rec["book"]
    held = quantities(raw["positions"])
    pos = {r["symbol"]: r for r in raw["positions"] if amount(r["positionAmt"])}
    expected = {s["symbol"]: s for s in book["after"]}
    actual = {o["symbol"]: o for o in raw["conditional"]}
    fills = defaultdict(Decimal)
    for t in raw["fills"]:
        fills[t["symbol"], str(t["orderId"]), t["side"]] += amount(t["qty"])
    net = defaultdict(Decimal)
    orders = {}
    terminal = True
    for t in rec["trades"]:
        q = amount(t["executed_qty"] or 0)
        if q == 0 and (
            (t["status"] == "CANCELED" and t.get("venue_status") in ("CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"))
            or (t["status"] == "REJECTED" and t.get("venue_status") in (None, "REJECTED"))
        ):
            continue
        key = t["symbol"], str(t["order_id"]), t["side"]
        if t["status"] != "FILLED" or q <= 0 or t["side"] not in ("BUY", "SELL") or key in orders:
            terminal = False
        orders[key] = q
        net[t["symbol"]] += q * (1 if t["side"] == "BUY" else -1)
    checks = {
        "no_intent": not state["mainnet_order_intent"],
        "no_open_orders": not raw["ordinary"],
        "before_after": held == quantities(raw["before"]["positions"]) == quantities(raw["after"]["positions"]),
        "can_trade": all(raw[k]["canTrade"] is True for k in ("before", "after")),
        "single_mode": raw["single"] is True,
        "ledger": terminal and held == {k: q for k, q in net.items() if q},
        "unique_orders": len({t["client_order_id"] for t in rec["trades"]}) == len(rec["trades"]),
        "fills": dict(fills) == orders and len({(t["symbol"], t["id"]) for t in raw["fills"]}) == len(raw["fills"]),
        "stop_book": book["after"] == book["before"]
        and set(held) == set(expected) == set(actual)
        and len(held) == len(raw["conditional"]) == len(book["after"]) == len({t["client_id"] for t in book["after"]}),
    }
    coverage = []
    for symbol, q in held.items():
        o = actual.get(symbol)
        x = expected.get(symbol)
        side = "SELL" if q > 0 else "BUY"
        valid = False
        if o and x:
            stop = amount(o["triggerPrice"])
            mark = amount(pos[symbol]["markPrice"])
            liq = amount(pos[symbol]["liquidationPrice"])
            valid = (
                stop == amount(x["trigger"]) > 0
                and x["client_id"] == o["clientAlgoId"]
                and x["side"] == o["side"] == side
                and o["positionSide"] == "BOTH"
                and o["workingType"] == "MARK_PRICE"
                and o["algoStatus"] == "NEW"
                and o["orderType"] == "STOP_MARKET"
                and str(o["closePosition"]).lower() == "true"
                and str(o["priceProtect"]).lower() == "false"
                and (liq < stop < mark if q > 0 else (mark < stop and (liq == 0 or stop < liq)))
            )
        coverage.append({"symbol": symbol, "quantity": str(q), "expected_side": side, "verified": valid})
    checks["stop_terms"] = all(i["verified"] for i in coverage)
    config = {r["symbol"]: r for r in raw["leverage"]}
    tiers = state["leverage_set"]
    checks["leverage"] = (
        len(config) == len(raw["leverage"])
        and set(held) <= set(tiers)
        and all(
            k in config
            and int(config[k]["leverage"]) == v
            and 0 < v <= 15
            and config[k]["marginType"].upper() in ("CROSS", "CROSSED")
            for k, v in tiers.items()
        )
    )
    income = raw["income"]
    checks["flows"] = all(
        t["asset"] == "USDT" and t["incomeType"] in {"REALIZED_PNL", "COMMISSION", "FUNDING_FEE"} for t in income
    )
    delta = (
        amount(raw["after"]["totalWalletBalance"])
        - amount(state["mainnet_pilot_principal"])
        - sum(amount(t["income"]) for t in income)
    )
    checks["wallet"] = not delta and amount(raw["after"]["totalWalletBalance"]) == amount(
        raw["before"]["totalWalletBalance"]
    )
    checks["baseline"] = amount(state["day_start_equity"]) > 0
    return {
        "matched": all(checks.values()),
        "requires_human": True,
        "checks": checks,
        "coverage": coverage,
        "ordinary": len(raw["ordinary"]),
        "conditional": len(raw["conditional"]),
        "fills": len(raw["fills"]),
        "orders": len(orders),
        "wallet_delta": str(delta),
        "daily_baseline": state["day_start_equity"],
        "leverage_changes": state["leverage_changes_used"],
        "income_types": dict(Counter(t["incomeType"] for t in income)),
    }


def snapshot(reader, state):
    flags = permission_summary(reader.get("permissions"))
    if flags["enableReading"] is not True or not flags["ipRestrict"] or any(flags[f] is not False for f in WRITE_FLAGS):
        raise AuditError("readonly-scope")
    single = (
        reader.get("position_mode")["dualSidePosition"] is False
        and reader.get("asset_mode")["multiAssetsMargin"] is False
    )
    start = state["mainnet_pilot_started_ms"]
    end = reader._read(FUTURES + "/fapi/v1/time")["serverTime"]
    if type(start) is not int or not 0 < end - start <= 32 * 86400000:
        raise AuditError("invalid-window")
    raw = {
        "before": reader.get("account"),
        "positions": as_rows(reader.get("positions")),
        "ordinary": as_rows(reader.get("ordinary_orders")),
        "conditional": as_rows(reader.get("conditional_orders")),
        "leverage": as_rows(reader.get("symbol_config")),
        "single": single,
        "fills": [],
        "income": [],
    }
    while start <= end:
        last = min(end, start + 6 * 86400000 - 1)
        for key, route in [("fills", "userTrades"), ("income", "income")]:
            raw[key].extend(signed_window(reader, route, start, last))
        start = last + 1
    raw["after"] = reader.get("account")
    return raw


def inspect_stopped(root):
    folder = root / ".beidou/live-mainnet"

    def local():
        return {
            name: (folder / name).read_bytes() if (folder / name).exists() else None
            for name in ["state.json", "trades.jsonl", "stop-journal.json", "cycles.jsonl", "KILL_SWITCH"]
        }

    original = local()
    state = json.loads(original["state.json"])
    if state["venue_host"] != "fapi.binance.com" or not state["continuous_budget_digest"]:
        raise AuditError("invalid-state")
    trades = [json.loads(line) for line in (original["trades.jsonl"] or b"").splitlines()]
    if trades and not original["stop-journal.json"]:
        raise AuditError("missing-journal")
    book = json.loads(original["stop-journal.json"] or b'{"before":[],"after":[]}')
    creds = [keychain(name, read_value=True) for name in SERVICES]
    if any(status != "present" for status, _ in creds):
        raise AuditError("readonly-unavailable")
    with httpx.Client(timeout=4, trust_env=False, follow_redirects=False) as cli:
        raw = snapshot(Reader(cli, creds[0][1], creds[1][1]), state)
    if local() != original:
        raise AuditError("journal-changed")
    return compare({"state": state, "book": book, "trades": trades}, raw)


if __name__ == "__main__":
    try:
        root = Path(__file__).resolve().parents[1]
        if (
            not sys.flags.isolated
            or Path.cwd().resolve() != root
            or root != Path(sys.prefix).resolve().parent
            or sys.argv[1:] != ["stopped-review"]
        ):
            raise AuditError("invalid-launch")
        jobs = subprocess.check_output(["/bin/launchctl", "list"], text=True, timeout=3)
        if any(
            row.split()[-1:] == ["com.beidou.live-mainnet"] and row.split()[0].isdigit() for row in jobs.splitlines()
        ):
            raise AuditError("resident-active")
        result = inspect_stopped(root)
        jobs = subprocess.check_output(["/bin/launchctl", "list"], text=True, timeout=3)
        if any(
            row.split()[-1:] == ["com.beidou.live-mainnet"] and row.split()[0].isdigit() for row in jobs.splitlines()
        ):
            raise AuditError("resident-active")
        print(json.dumps(result))
    except Exception as exc:
        print(
            json.dumps(
                {
                    "requires_human": True,
                    "matched": False,
                    "unverified": exc.public["issue"] if isinstance(exc, AuditError) else type(exc).__name__,
                }
            )
        )
