"""One writer for the release's own perpetual archive. Only public fapi GETs."""

from __future__ import annotations

import fcntl
import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from beidou_data.binance_public import PublicClient, funding_to_frame
from beidou_data.mainnet_pool import ROOT, SOURCE, atomic, publish
from beidou_data.pool import DAY_MS
from beidou_data.store import write_parquet_atomically
from beidou_data.universe import UniverseConfig, eligible_symbols
from beidou_shared.binance_rules import parse_exchange_info
from beidou_shared.config import load_yaml

HOUR = 3_600_000


def merge(path: Path, old: pd.DataFrame, fresh: pd.DataFrame, key: str) -> pd.DataFrame:
    if fresh.empty:
        return old
    if fresh[key].duplicated().any() or not fresh[key].is_monotonic_increasing:
        raise ValueError(f"invalid order: {path}")
    if old.empty:
        return fresh
    a = old.set_index(key)
    b = fresh.set_index(key)
    shared = a.index.intersection(b.index)
    cols = ["funding_rate"] if key == "funding_time" else list(a.columns)
    if not np.allclose(a.loc[shared, cols], b.loc[shared, cols], rtol=1e-10, atol=1e-10):
        raise ValueError(f"conflicting public data: {path}")
    add = fresh[~fresh[key].isin(a.index)]
    return pd.concat([old, add], ignore_index=True).sort_values(key).reset_index(drop=True) if len(add) else old


def bars(client: PublicClient, symbol: str, interval: str, cut: int, listed: int) -> pd.DataFrame:
    step, n = (HOUR, 1442) if interval == "1h" else (DAY_MS, 30)
    through = cut // step * step - step
    start = max(through - (n - 1) * step, listed // step * step)
    path = ROOT / "klines" / symbol / (interval + ".parquet")
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    if start > through:
        return pd.DataFrame()
    frame = old
    if len(old):
        times = old.open_time
        if not times.is_monotonic_increasing or not times.is_unique or times.iloc[-1] > through:
            raise ValueError(f"invalid stored timestamps: {path}")
        required = pd.Index(range(start, through + step, step))
        gaps = required.difference(pd.Index(times.tail(n)))
        first = min(int(gaps.min()), int(times.iloc[-1]) + step) if len(gaps) else through + step
    else:
        first = start
    if first <= through:
        cursor = first
        while cursor <= through:
            size = min(499, 1 + (through - cursor) // step)
            time.sleep(0.055)
            page = client.klines(symbol, interval, start_ms=cursor, end_ms=through + step - 1, limit=size)
            if page.open_time.tolist() != list(range(cursor, cursor + size * step, step)):
                raise ValueError(f"incomplete public klines: {symbol} {interval} {cursor}")
            frame = merge(path, frame, page, "open_time")
            cursor += size * step
    sample = frame[frame.open_time >= start]
    if (
        sample.open_time.tolist() != list(range(start, through + step, step))
        or not (sample.close_time == sample.open_time + step - 1).all()
        or not np.isfinite(sample.to_numpy(dtype=float)).all()
        or (sample.low <= 0).any()
        or (sample[["volume", "quote_volume", "trades"]] < 0).any().any()
        or (sample.high < sample[["open", "close", "low"]].max(axis=1)).any()
        or (sample.low > sample[["open", "close"]].min(axis=1)).any()
    ):
        raise ValueError(f"invalid closed bars: {path}")
    if frame is not old:
        write_parquet_atomically(frame, path)
    return sample


def settlements(client: PublicClient, cut: int) -> dict[str, list[dict[str, Any]]]:
    # One request per settlement hour across all contracts. Refuse truncated responses.
    result: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for start in range(cut // HOUR * HOUR - 25 * HOUR, cut + 1, HOUR):
        end = min(cut, start + HOUR - 1)
        time.sleep(0.65)
        rows = client.get("/fapi/v1/fundingRate", {"startTime": start, "endTime": end, "limit": 1000})
        if not isinstance(rows, list) or len(rows) >= 1000:
            raise ValueError("funding hour incomplete")
        for row in rows:
            if not start <= row["fundingTime"] <= end:
                raise ValueError("unexpected settlement time")
            result[row["symbol"]].append(row)
    return result


def funding(client: PublicClient, symbol: str, cut: int, listed: int, rows: list[dict[str, Any]]) -> None:
    path = ROOT / "funding" / (symbol + ".parquet")
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    start = max(listed, cut - 1442 * HOUR)
    if len(old):
        start = int(old.funding_time.iloc[-1])
    if start < cut - 25 * HOUR:
        time.sleep(0.65)
        inc = client.funding_history(symbol, start, cut, pause_seconds=0.65)
    else:
        inc = funding_to_frame([*rows])
        if len(inc) != len(rows):
            raise ValueError(f"duplicate settlement: {symbol}")
    frame = merge(path, old, inc, "funding_time")
    if frame.empty and listed > cut - 8 * HOUR:
        return
    if (
        frame.empty
        or not frame.funding_time.is_monotonic_increasing
        or not frame.funding_time.is_unique
        or not cut - 8 * HOUR <= frame.funding_time.iloc[-1] <= cut
        or not np.isfinite(frame.funding_rate).all()
    ):
        raise ValueError(f"invalid funding: {symbol}")
    if frame is not old:
        write_parquet_atomically(frame, path)


def sync(client: PublicClient, config: UniverseConfig) -> dict[str, int]:
    cut = client.server_time_ms()
    if client.base_url != SOURCE or abs(cut - time.time() * 1000) > 60_000:
        raise ValueError("unexpected public market or clock")
    info = client.exchange_info()
    eligible = eligible_symbols(parse_exchange_info(info), config)
    starts = {item["symbol"]: int(item["onboardDate"]) for item in info["symbols"] if item["symbol"] in eligible}
    if not set(config.always_include) <= set(eligible) or len(eligible) < config.top_n:
        raise ValueError("incomplete contract list")
    rates = settlements(client, cut)
    volumes = {}
    young = []
    for symbol in eligible:
        if not symbol.isalnum() or not 0 < starts[symbol] <= cut:
            raise ValueError(f"unexpected contract: {symbol}")
        daily = bars(client, symbol, "1d", cut, starts[symbol])
        bars(client, symbol, "1h", cut, starts[symbol])
        funding(client, symbol, cut, starts[symbol], rates[symbol])
        if len(daily) < 30:
            young.append(symbol)
        else:
            volumes[symbol] = float(daily.quote_volume.sum())
    if len(volumes) < config.top_n or not set(config.always_include) <= set(volumes):
        raise ValueError("insufficient mature market")
    if client.server_time_ms() // DAY_MS != cut // DAY_MS:
        raise ValueError("UTC day changed during sync")
    publish(cut, volumes, young)
    return {"cut": cut, "eligible": len(eligible), "ranked": len(volumes), "young": len(young)}


def run_sync() -> None:
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if ROOT.is_symlink() or ROOT.resolve() == Path(".beidou/data").resolve():
        raise ValueError("mainnet market needs a private directory")
    with (ROOT / "sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = ROOT / "sync-status.json"
        try:
            with PublicClient(SOURCE, trust_env=False, max_retries=2) as client:
                report = sync(client, UniverseConfig.from_mapping(load_yaml("config/universe.yaml")))
            atomic(status, json.dumps(dict(ok=True, **report)).encode())
            print(json.dumps(report))
        except Exception as exc:
            atomic(status, json.dumps({"ok": False, "at": int(time.time() * 1000), "error": str(exc)[:300]}).encode())
            raise
