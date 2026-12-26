"""The holdout freeze ended on 2026-09-27. Keep the historical digest and universe checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from beidou_live.composition import load_registry
from beidou_live.config import live_config, load_profile
from beidou_live.engine import construction_fingerprint

ROOT = Path(__file__).resolve().parents[2]

#: 2026-09-17 起 armed 循环持有的那套构造：D1 `exempt_crossings`、D2 `flat_inside_band`、
#: D3 `band_entry_multiple: 2.0` 同时打开，payload v9。**这不是 `46b8d731530a` 的别名**，它是另一
#: 本账——`beidou_live/construction.py` 的 v9 那段写明了为什么这一次没有别名。
#:
#: 上一轮钉的 `46b8d731530a2f2375f816a1de69e4c357e41a682816c4d947832617550d2a10` 不再是 shipped 的那
#: 套，但它仍然是 `tests/live/test_construction_identity.py` 的 `FROZEN`：历史不重写，那套构造确实
#: 被冻过，AFTER_V7 与 AFTER_TRAILING_ACTIVATE 仍然解析到它。
FROZEN_CONSTRUCTION = "0c555e1c837e342a8af1edca0089b12461a9bdbe3b9a0f122142c63d6ba54bd7"


def test_universe_rotation_does_not_change_construction() -> None:
    payload = load_profile(str(ROOT / "config" / "live.demo.yaml"))
    registry = load_registry(str(ROOT / payload.get("registry", "config/alpha_registry.yaml")))
    full = live_config(payload, list(registry.universe), registry, dry_run=True)
    single = live_config(payload, ["BTCUSDT"], registry, dry_run=True)
    assert construction_fingerprint(full)["digest"] == construction_fingerprint(single)["digest"]


@pytest.mark.archive
def test_the_frozen_digest_is_the_one_the_live_loop_recorded() -> None:
    """钉的是循环真正持有过的那套，不是从配置里推出来的一个数。

    读 `cycles.jsonl` 而不是 `state.json`：后者是循环此刻持有的那套，前者是它逐周期写下的记录。
    本机没有实盘记录时跳过——CI 上没有 `.beidou/live`。
    """
    import json

    path = ROOT / ".beidou" / "live" / "cycles.jsonl"
    if not path.exists():
        pytest.skip("live cycles are not in this checkout")
    seen = {
        str(row.get("construction"))
        for row in (json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
        if row.get("construction") and not row.get("dry_run")
    }
    assert FROZEN_CONSTRUCTION in seen, "钉的这个摘要从未出现在 armed 实盘记录里"
