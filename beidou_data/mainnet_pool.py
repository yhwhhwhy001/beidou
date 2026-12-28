"""Private daily volume snapshot for the personal mainnet release. No demo membership inputs."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from pathlib import Path

from beidou_data.pool import DAY_MS, LivePool, UniverseUpdate, refresh_selection
from beidou_data.universe import UniverseConfig, eligible_symbols, rank_with_hysteresis
from beidou_shared.types import InstrumentRules

ROOT = Path(".beidou/mainnet-market")
SNAPSHOT = ROOT / "ranking.json"
SOURCE = "https://fapi.binance.com"


def atomic(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def publish(now: int, volumes: dict[str, float], young: list[str]) -> None:
    body = json.dumps(
        {"source": SOURCE, "at": now, "days": 30, "volumes": volumes, "young": sorted(young)},
        sort_keys=True,
        allow_nan=False,
    )
    atomic(SNAPSHOT, json.dumps({"body": body, "sha256": hashlib.sha256(body.encode()).hexdigest()}).encode())


def read_ranking(config: UniverseConfig, now: int) -> tuple[dict[str, float], set[str]]:
    try:
        packet = json.loads(SNAPSHOT.read_bytes())
        body = packet["body"]
        if hashlib.sha256(body.encode()).hexdigest() != packet["sha256"]:
            raise ValueError("checksum mismatch")
        row = json.loads(body)
        at = row["at"]
        if row["source"] != SOURCE or at // DAY_MS != now // DAY_MS or at > now + 60000:
            raise ValueError("missing current UTC day")
        if row["days"] != config.volume_lookback_days or config.min_age_days != 30:
            raise ValueError("unexpected ranking horizon")
        volumes = row["volumes"]
        young = set(row["young"])
        if (
            not isinstance(volumes, dict)
            or len(volumes) < config.top_n
            or young.intersection(volumes)
            or not set(config.always_include) <= volumes.keys()
            or any(not s.endswith(config.quote_asset) or not math.isfinite(v) or v < 0 for s, v in volumes.items())
        ):
            raise ValueError("invalid coverage or volume")
        return volumes, young
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"mainnet daily ranking unavailable: {exc}") from exc


def cold_start(config: UniverseConfig) -> list[str]:
    volumes, _ = read_ranking(config, time.time_ns() // 1000000)
    return rank_with_hysteresis(
        volumes,
        volumes,
        (),
        enter_rank=config.enter_rank,
        exit_rank=config.exit_rank,
        top_n=config.top_n,
        always_include=config.always_include,
    )


class MainnetPool(LivePool):
    independent = True

    async def select(
        self,
        previous: Sequence[str],
        rules: Mapping[str, InstrumentRules],
        *,
        gate: Callable[[list[str]], Awaitable[Collection[str]]] | None = None,
    ) -> UniverseUpdate:
        now = await self._client.server_time_ms()
        volumes, young = read_ranking(self.config, now)
        if set(eligible_symbols(rules, self.config)) != set(volumes) | young:
            raise ValueError("mainnet snapshot and tradable contracts disagree")
        blocked = set(await gate(sorted(volumes))) if gate else set()
        return refresh_selection(volumes, rules, self.config, previous, now, blocked)
