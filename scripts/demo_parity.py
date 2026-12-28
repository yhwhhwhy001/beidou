"""Offline Demo replay with a separate USDT budget. No exchange adapter or live mode."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from beidou_alpha.model import AlphaModel
from beidou_data.pool import UniverseUpdate
from beidou_live.config import build_model_from_profile, live_config, load_profile, registry_evidence_problems
from beidou_live.engine import CONTINUOUS_PAPER_GATE, LiveConfig, LiveEngine, construction_fingerprint
from beidou_live.engine import PAPER_DEMO_GATE as GATE
from beidou_live.lock import SingleInstanceLock
from beidou_live.mainnet_execution import MAINNET_EQUITY_LIMIT, MainnetExecutionBlocked, MainnetLimits
from beidou_live.paper import PaperVenue, paper_wallet_check
from beidou_live.state import StateStore
from beidou_shared.binance_rules import parse_exchange_info
from beidou_shared.types import InstrumentRules

HOUR = 3_600_000
DELAY = 59_000
BALANCE = Decimal("150.25")


def check(condition: object, message: object) -> None:
    if not condition:
        raise ValueError(message)


def configuration(
    symbols: Sequence[str], out: Path, capital: Decimal = BALANCE, *, research_vol: float | None = None
) -> tuple[AlphaModel, LiveConfig]:
    profile = load_profile("config/live.demo.yaml")
    model, registry = build_model_from_profile(profile)
    check(not registry_evidence_problems(registry, profile), "Demo registry mismatch")
    if research_vol is not None:
        # Baseline registry checked above. Alternate sizing is a research scenario, never evidence for deployment.
        profile["portfolio"]["vol_target"] = research_vol
        model, registry = build_model_from_profile(profile)
    cfg = live_config(profile, symbols, registry, dry_run=False)
    check(cfg.account_gate is None and cfg.universe_refresh and not cfg.universe_pinned, "Expected dynamic Demo")
    check((cfg.leverage_mode, cfg.leverage_hysteresis, cfg.leverage_daily_changes) == ("by_vol", 24, 10), "Tier drift")
    limits = MainnetLimits(Decimal(15), Decimal(18), Decimal(60), Decimal(1), 10, capital, Decimal(50), "side_minimum")
    limits.check_pilot_budget(float(capital + 10))
    tiers = tuple(t for t in cfg.leverage_tiers if t <= limits.leverage)
    return model, replace(
        cfg,
        account_gate=GATE if research_vol is None else CONTINUOUS_PAPER_GATE,
        mainnet_limits=limits,
        leverage_tiers=tiers,
        kill_switch_path=out / "KILL_SWITCH",
        kill_switch_paths=(),
    )


class Archive:
    """Use the recorded pool decision only when it was available. No reranking with today's constituents."""

    def __init__(self, root: Path) -> None:
        for name, expected in json.loads((root / "hashes.json").read_bytes()).items():
            check(hashlib.sha256((root / name).read_bytes()).hexdigest() == expected, f"Input changed: {name}")
        schedule = json.loads((root / "schedule.json").read_bytes())
        self.bar = self.start = int(schedule["start"])
        self.end = int(schedule["end"])
        self.initial = schedule["initial"]
        self.updates = {int(k): v for k, v in schedule["updates"].items()}
        self.rules = parse_exchange_info(json.loads((root / "rules.json").read_bytes())["exchange_info"])
        self.bars: dict[str, pd.DataFrame] = {}
        self.funding: dict[str, pd.DataFrame] = {}
        self.events: dict[int, list[tuple[str, int, float, float]]] = {}
        for s in schedule["sources"]:
            check(self.rules[s].tradable, f"Untradable: {s}")
            self.bars[s] = pd.read_parquet(root / f"{s}.parquet")
            f = self.funding[s] = pd.read_parquet(root / f"{s}-funding.parquet")
            # Assign settlement to the first decision at or after its timestamp.
            for row in f[f.funding_time > self.start].to_dict("records"):
                t = int(row["funding_time"])
                self.events.setdefault(((t - DELAY - 1) // HOUR) * HOUR, []).append(
                    (s, t, float(row["mark_price"]), float(row["funding_rate"]))
                )

    async def select(
        self,
        previous: Sequence[str],
        rules: Mapping[str, InstrumentRules],
        *,
        gate: Callable[[list[str]], Awaitable[Collection[str]]] | None = None,
    ) -> UniverseUpdate:
        check(gate is None, "Historical snapshots require the original ungated pool")
        u = self.updates.get(self.bar)
        if not u:
            raise LookupError("No observed refresh on this bar")
        check(self.bar + HOUR <= u["at_ms"] <= self.now_ms(), "Pool timestamp mismatch")
        fresh = tuple(u["symbols"])
        check(all(rules[s].tradable for s in fresh), "Unknown pool member")
        return UniverseUpdate(
            fresh,
            tuple(sorted(set(fresh) - set(previous))),
            tuple(sorted(set(previous) - set(fresh))),
            u["at_ms"],
            u["volumes"],
        )

    def now_ms(self) -> int:
        return self.bar + HOUR + DELAY

    async def sleep(self, seconds: float) -> None:
        pass

    async def closed_bars(self, symbols: Sequence[str], interval: str, limit: int) -> dict[str, pd.DataFrame]:
        check(interval == "1h", "Not hourly")
        result = {}
        for s in symbols:
            df = self.bars[s]
            rows = df[df.open_time <= self.bar].tail(limit)
            check(
                rows.open_time.tolist() == list(range(self.bar - (limit - 1) * HOUR, self.bar + 1, HOUR)),
                f"Missing bars: {s}",
            )
            result[s] = rows
        return result

    async def funding_rates(self, symbols: Sequence[str]) -> dict[str, float]:
        return {
            s: float(self.funding[s].loc[self.funding[s].funding_time <= self.bar + HOUR, "funding_rate"].iloc[-1])
            for s in symbols
        }

    async def funding_history(self, symbols: Sequence[str], start_ms: int) -> dict[str, pd.Series]:
        result = {}
        for s in symbols:
            f = self.funding[s]
            rows = f[f.funding_time.between(start_ms, self.bar + HOUR)]
            result[s] = pd.Series(
                rows.funding_rate.to_numpy(), index=pd.to_datetime(rows.funding_time, unit="ms", utc=True)
            )
        return result

    def settle(self, venue: PaperVenue) -> None:
        known = {x["tranId"] for x in venue.income_log}
        for s, t, mark, rate in self.events.get(self.bar, []):
            qty = venue.qty.get(s, 0)
            key = f"funding-{s}-{t}"
            if qty and rate and key not in known:
                income = -qty * mark * rate
                check(math.isfinite(income) and mark > 0, "Invalid settlement")
                venue.balance += income
                venue.income_log.append(
                    {
                        "symbol": s,
                        "time": t,
                        "income": income,
                        "incomeType": "FUNDING_FEE",
                        "asset": "USDT",
                        "tranId": key,
                    }
                )


async def replay(
    archive: Path,
    out: Path,
    bps: int,
    capital: Decimal = BALANCE,
    restart: bool = False,
    hours: int | None = None,
    *,
    research_vol: float | None = None,
    protection: bool = False,
    loss_budget: Decimal | None = None,
) -> None:
    market = Archive(archive)
    store = StateStore(out)
    gate = GATE if research_vol is None else CONTINUOUS_PAPER_GATE
    os.environ[gate.cap_env] = str(capital + 10)
    wallet = out / "paper_venue.json"

    async def boot() -> tuple[PaperVenue, LiveEngine]:
        model, cfg = configuration(market.initial, out, capital, research_vol=research_vol)
        if loss_budget is not None:
            if cfg.mainnet_limits is None or not protection or research_vol is None:
                raise ValueError("loss budget requires continuous protected replay")
            cfg = replace(cfg, mainnet_limits=replace(cfg.mainnet_limits, continuous_loss_usdt=loss_budget))
        venue = PaperVenue(
            rules=market.rules, balance=float(capital), fee_rate=bps / 10_000, state_path=wallet, now_ms=market.now_ms
        )
        engine_cls = LiveEngine
        if protection:
            from scripts.protected_replay import ProtectedReplay

            engine_cls = ProtectedReplay
        engine = engine_cls(
            cfg, model=model, market=market, venue=venue, clock=market, store=store, pool=market, record_metrics=False
        )
        await engine.startup()
        return venue, engine

    venue, engine = await boot()
    end = market.end if hours is None else min(market.end, market.start + (hours - 1) * HOUR)
    expected = market.initial
    path = []
    stop = None
    with (out / "path.jsonl").open("x") as stream:
        for i, stamp in enumerate(range(market.start, end + 1, HOUR)):
            if restart and i and i % 109 == 0:
                before = engine.state
                venue, engine = await boot()
                for field in (
                    "last_bar_ms",
                    "last_income_ms",
                    "leverage_changes_used",
                    "mainnet_pilot_day_stop",
                    "continuous_freeze",
                    "universe",
                ):
                    check(getattr(before, field) == getattr(engine.state, field), f"Restart drift: {field}")
            market.bar = stamp
            if stamp in market.updates:
                expected = market.updates[stamp]["symbols"]
            market.settle(venue)
            try:
                record = await engine.guarded_cycle(stamp)
            except MainnetExecutionBlocked:
                if engine.state.mainnet_pilot_stop != MAINNET_EQUITY_LIMIT:
                    raise
                venue.save()
                terminal = store.read_jsonl(store.cycles_path)[-1]
                check(not terminal["orders"] and (out / "KILL_SWITCH").is_file(), "Unconfirmed stop")
                check(not store.load().mainnet_order_intent, "Unresolved order at stop")
                stop = {
                    "bar": stamp,
                    "reason": engine.state.mainnet_pilot_stop,
                    "equity": (await venue.account()).equity,
                }
                break
            check(record and record.get("contributions") and not record["inputs"]["dropped"], f"Failed bar {stamp}")
            check(
                engine.universe == expected and not engine.state.mainnet_order_intent,
                "Universe or pending order mismatch",
            )
            check(
                max(venue.leverage.values()) <= 10
                and engine.state.leverage_changes_used <= engine.config.leverage_daily_changes,
                "Tier limit",
            )
            check(not engine.state.mainnet_pilot_stop and not (out / "KILL_SWITCH").exists(), "Stop latched")
            venue.save()
            account = await venue.account()
            positions = {s: qty * venue.prices[s] for s, qty in venue.qty.items() if qty}
            row: dict[str, Any] = {
                "bar": stamp,
                "equity": account.equity,
                "wallet": venue.balance,
                "positions": positions,
                "gross": math.fsum(map(abs, positions.values())),
                "tiers": venue.leverage.copy(),
                "used": engine.state.leverage_changes_used,
            }
            if loss_budget is not None:
                row["freeze"] = engine.state.continuous_freeze
            path.append(row)
            stream.write(json.dumps(row) + "\n")
    cycles = store.read_jsonl(store.cycles_path)
    trades = store.read_jsonl(store.trades_path)
    check(len(path) + int(stop is not None) == len(cycles), "Cycle mismatch")
    check(all(t["status"] == "FILLED" for t in trades), "Unexpected order status")
    check(len({t["client_order_id"] for t in trades}) == len(trades) == len(venue.orders), "Duplicate/missing fill")
    qty: defaultdict[str, Decimal] = defaultdict(Decimal)
    locked = {r["bar_open_ms"] for r in cycles if "MAINNET_DAILY_LOSS_LIMIT" in r.get("guard_reasons", [])}
    for t in trades:
        qty[t["symbol"]] += Decimal(str(t["executed_qty"])) * (1 if t["side"] == "BUY" else -1)
        if not t["reduce_only"]:
            check(t["bar_open_ms"] not in locked, "Risk added under daily lock")
            check(float(t["executed_qty"]) * float(t["avg_price"]) <= 15 + 1e-8, "Order limit")
    check(all(qty[s] == Decimal(str(venue.qty.get(s, 0))) for s in set(qty) | set(venue.qty)), "Position mismatch")
    issue = paper_wallet_check(
        wallet,
        store.read_jsonl(store.attribution_path),
        engine.state.last_income_ms,
        funding_watermark=engine.state.last_funding_ms,
    )
    check(issue is None, issue)
    income: defaultdict[str, float] = defaultdict(float)
    for event in venue.income_log:
        income[event["incomeType"]] += float(event["income"])
    residual = venue.balance - float(capital) - math.fsum(income.values())
    check(abs(residual) < 1e-7, "Wallet mismatch")
    result = {
        "construction": construction_fingerprint(engine.config)["digest"],
        "capital": str(capital),
        "research_vol": research_vol,
        "loss_budget": str(loss_budget) if loss_budget is not None else None,
        "freeze": engine.state.continuous_freeze,
        "bps": bps,
        "hours": len(path),
        "stop": stop,
        "restarts": engine.state.restarts,
        "orders": len(trades),
        "reductions": sum(t["reduce_only"] for t in trades),
        "daily_locks": len(locked),
        "income": income,
        "residual": residual,
        "max_gross": max(p["gross"] for p in path),
        "max_symbol": max((abs(x) for p in path for x in p["positions"].values()), default=0),
        "final_equity": (await venue.account()).equity,
        "max_leverage": max(max(p["tiers"].values()) for p in path),
        "max_daily_changes": max(p["used"] for p in path),
        "exit_bars": sum(bool(r.get("exit_events")) for r in cycles),
    }
    (out / "result.json").write_text(json.dumps(result, indent=2))
    print(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--cost", type=int, choices=(7, 14), default=7)
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--sensitivity", action="store_true", help="Hypothetical 400 USDT simulator only")
    parser.add_argument("--hours", type=int)
    args = parser.parse_args()
    args.out.mkdir(mode=0o700)
    with SingleInstanceLock(args.out / "writer.lock"):
        asyncio.run(
            replay(
                args.archive,
                args.out,
                args.cost,
                Decimal(400) if args.sensitivity else BALANCE,
                args.restart,
                args.hours,
            )
        )
