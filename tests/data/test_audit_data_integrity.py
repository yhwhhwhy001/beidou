import asyncio
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from beidou_data.metrics_snapshot import snapshot_metrics
from beidou_data.spot import SpotMapping, read_spot_map, write_spot_map
from beidou_data.store import MetricsStore


async def test_deadline_keeps_completed_symbols(tmp_path: Path) -> None:
    class Client:
        async def get(self, _path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if params["symbol"] == "LATE":
                await asyncio.Event().wait()
            return [{"timestamp": 600_000, "sumOpenInterest": 23, "sumOpenInterestValue": 45}]

    store = MetricsStore(tmp_path, kind="metrics_snapshot")
    progress: dict[str, Any] = {}
    task = asyncio.create_task(snapshot_metrics(Client(), store, ["FAST", "LATE"], progress=progress))
    try:
        async with asyncio.timeout(2):
            while not progress.get("stored"):
                await asyncio.sleep(0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert progress["stored"] == {"FAST": 1}
    assert store.load("FAST")["sum_open_interest"].tolist() == [23]
    assert store.load("LATE").empty


def test_partial_poll_keeps_already_observed_fields(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path, kind="metrics_snapshot")
    store.append("BTCUSDT", pd.DataFrame({"open_time": [0], "sum_open_interest": [20.0], "ratio": [1.2]}))
    store.append("BTCUSDT", pd.DataFrame({"open_time": [0], "sum_open_interest": [21.0], "ratio": [float("nan")]}))
    assert store.load("BTCUSDT")[["sum_open_interest", "ratio"]].iloc[0].tolist() == [21.0, 1.2]


def test_research_reads_only_the_mapping_that_passed_alignment(tmp_path: Path) -> None:
    mappings = {"X": SpotMapping("X", "Y", 1e12), "BTC": SpotMapping("BTC", "BTC", 1.0)}
    write_spot_map(tmp_path, mappings, {"interval": "1h"})
    assert read_spot_map(tmp_path, verified_only=True, interval="1h") == {}
    write_spot_map(
        tmp_path, mappings, {"interval": "1h", "verified_pairs": {"BTC": {"spot": "BTC", "multiplier": 1.0}}}
    )
    assert read_spot_map(tmp_path, verified_only=True, interval="1h") == {"BTC": mappings["BTC"]}
    assert read_spot_map(tmp_path, verified_only=True, interval="5m") == {}
