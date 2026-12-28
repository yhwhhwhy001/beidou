"""Public sizing and optional signed readback for a dedicated Binance futures test account."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from contextlib import aclosing
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_shared.binance_rules import parse_symbol_rules
from beidou_shared.types import VenueError

HOST = "https://testnet.binancefuture.com"
SYMBOLS = ("XRPUSDT", "ADAUSDT", "DOGEUSDT", "SOLUSDT", "ETHUSDT", "BTCUSDT")
KEY_NAMES = ("BEIDOU_TESTNET_BINANCE_API_KEY", "BEIDOU_TESTNET_BINANCE_API_SECRET")
PUBLIC_PATHS = frozenset({"/fapi/v1/time", "/fapi/v1/exchangeInfo", "/fapi/v1/premiumIndex"})
ACCOUNT_PATHS = frozenset(
    {
        "/fapi/v2/account",
        "/fapi/v2/positionRisk",
        "/fapi/v1/openOrders",
        "/fapi/v1/openAlgoOrders",
        "/fapi/v1/positionSide/dual",
        "/fapi/v1/multiAssetsMargin",
        "/fapi/v1/symbolConfig",
    }
)


class ReadOnlyTestnet(BinanceRestClient):
    def __init__(self, key: str = "", secret: str = "", **kwargs: Any):
        super().__init__(HOST, key, secret, trust_env=False, **kwargs)

    async def _request(self, method: str, path: str, params: dict[str, Any], *, signed: bool) -> Any:
        if self.rest_url != HOST or method != "GET" or path not in (ACCOUNT_PATHS if signed else PUBLIC_PATHS):
            raise VenueError("only testnet reads are allowed")
        return await super()._request(method, path, params, signed=signed)


def size_at_mark(symbol: dict[str, Any], mark: Decimal) -> dict[str, str]:
    if not mark.is_finite() or mark <= 0:
        raise ValueError("invalid mark")
    filters = {row["filterType"]: row for row in symbol["filters"]}
    if (
        symbol.get("marginAsset") != "USDT"
        or not {"MARKET", "STOP_MARKET"}.issubset(symbol.get("orderTypes", []))
        or not all(
            Decimal(str(filters[name][key])).is_finite() and Decimal(str(filters[name][key])) > 0
            for name, key in (
                ("PRICE_FILTER", "tickSize"),
                ("MARKET_LOT_SIZE", "stepSize"),
                ("MARKET_LOT_SIZE", "minQty"),
                ("MARKET_LOT_SIZE", "maxQty"),
                ("MIN_NOTIONAL", "notional"),
            )
        )
    ):
        raise ValueError("incomplete test contract rules")
    rule = parse_symbol_rules(symbol)
    if rule is None or not rule.tradable or rule.quote_asset != "USDT" or rule.max_market_qty is None:
        raise ValueError("not a tradable USDT perpetual")
    quantity = max(rule.min_qty, rule.min_notional / mark)
    quantity = (quantity / rule.step_size).to_integral_value(rounding=ROUND_CEILING) * rule.step_size
    if quantity > rule.max_market_qty:
        raise ValueError("minimum exceeds maximum market quantity")
    return {
        "symbol": rule.symbol,
        "mark": str(mark),
        "tick": str(rule.tick_size),
        "market_step": str(rule.step_size),
        "minimum_notional": str(rule.min_notional),
        "minimum_market_quantity_at_mark": str(quantity),
        "notional_at_mark": str(quantity * mark),
    }


async def public_preflight(client: ReadOnlyTestnet) -> dict[str, Any]:
    await client.sync_clock()
    exchange, marks = await asyncio.gather(client.get("/fapi/v1/exchangeInfo"), client.get("/fapi/v1/premiumIndex"))
    contracts = {row["symbol"]: row for row in exchange["symbols"] if row["symbol"] in SYMBOLS}
    prices = {row["symbol"]: row for row in marks if row["symbol"] in SYMBOLS}
    rows = [
        size_at_mark(contracts[symbol], Decimal(prices[symbol]["markPrice"])) | {"mark_time_ms": prices[symbol]["time"]}
        for symbol in SYMBOLS
    ]
    return {"host": HOST, "exchange_time_ms": client._timestamp_ms(), "symbols": rows}


async def account_preflight(client: ReadOnlyTestnet, symbol: str) -> dict[str, Any]:
    await client.sync_clock()
    venue = BinanceUsdmVenue(client)
    account = await venue.account()
    positions = await venue.positions()
    ordinary = await client.get("/fapi/v1/openOrders", signed=True)
    if not isinstance(ordinary, list):
        raise VenueError("ordinary order book unreadable")
    conditional = await venue.has_open_algo_orders()
    hedge = await venue.hedge_mode()
    margin = await venue.margin_mode()
    leverage = (await venue.configured_leverage()).get(symbol)
    quantities = {key: position.qty for key, position in positions.items()}
    account_quantities = {key: position.qty for key, position in account.positions.items()}
    checks = {
        "positions_agree": quantities == account_quantities,
        "flat": not quantities and not account_quantities,
        "no_ordinary_orders": not ordinary,
        "no_conditional_orders": not conditional,
        "one_way": not hedge,
        "single_asset": not margin["multi_assets"],
        "trade_enabled": account.can_trade,
        "positive_margin": account.margin_fields_reliable and account.available_balance > 0,
    }
    return {
        "host": HOST,
        "symbol": symbol,
        "account_state_checks_pass": all(checks.values()),
        "configured_leverage": leverage,
        "isolated_margin": symbol in margin["isolated_symbols"],
        "checks": checks,
        "exchange_time_ms": client._timestamp_ms(),
    }


async def run(account_symbol: str | None) -> dict[str, Any]:
    key, secret = (os.environ.get(name, "").strip() for name in KEY_NAMES) if account_symbol else ("", "")
    if account_symbol and not (key and secret):
        raise ValueError("dedicated testnet credentials are absent")
    if account_symbol and key in {os.environ.get("BEIDOU_BINANCE_API_KEY"), os.environ.get("BEIDOU_MAINNET_API_KEY")}:
        raise ValueError("testnet key matches a configured Demo or mainnet key")
    async with aclosing(ReadOnlyTestnet(key, secret, max_retries=0)) as client:
        return await account_preflight(client, account_symbol) if account_symbol else await public_preflight(client)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-symbol", choices=SYMBOLS, help="Opt in to signed reads using dedicated credentials")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(run(args.account_symbol))
    except (VenueError, ValueError, InvalidOperation, KeyError, TypeError, OSError) as exc:
        print(json.dumps({"host": HOST, "error_type": type(exc).__name__, "venue_code": getattr(exc, "code", None)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result.get("account_state_checks_pass", True) else 2


if __name__ == "__main__":
    raise SystemExit(main())
