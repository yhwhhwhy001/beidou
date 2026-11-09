from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from beidou_governance.promote import closed_observation

START = datetime(2026, 11, 9, 6, tzinfo=UTC)


def _row(hour: int, before: str, after: str, **extra: object) -> dict[str, object]:
    return {
        "at": (START + timedelta(hours=hour)).isoformat(),
        "action": "APPLY",
        "registry_path": "config/alpha_registry.yaml",
        "before_digest": before,
        "after_digest": after,
        **extra,
    }


def _closed(rows: list[dict[str, object]], current: str = "new") -> bool:
    return closed_observation(
        "".join(json.dumps(row) + "\n" for row in rows),
        since=START,
        now=START + timedelta(hours=8),
        anchor="original",
        current_digest=current,
        registry_path=Path("/checkout/config/alpha_registry.yaml"),
        root=Path("/checkout"),
    )


def test_prior_gap_is_retained_and_the_recovery_chain_has_an_explicit_anchor() -> None:
    assert _closed([_row(-1, "historic", "historic"), _row(1, "original", "new")])


def test_an_empty_recovery_log_still_verifies_the_current_file() -> None:
    assert _closed([], current="original")
    assert not _closed([], current="changed-without-a-transaction")


@pytest.mark.parametrize("fault", ["anchor", "gap", "rollback", "file", "path", "future", "order", "missing"])
def test_the_recovery_chain_refuses_unexplained_or_invalid_writes(fault: str) -> None:
    rows = [_row(1, "original", "next"), _row(2, "next", "new")]
    current = "new"
    if fault == "anchor":
        rows[0]["before_digest"] = "wrong"
    elif fault == "gap":
        rows[1]["before_digest"] = "wrong"
    elif fault == "rollback":
        rows[1]["action"] = "ROLLBACK"
    elif fault == "file":
        current = "edited"
    elif fault == "path":
        rows[1]["registry_path"] = "config/other.yaml"
    elif fault == "future":
        rows[1]["at"] = (START + timedelta(hours=9)).isoformat()
    elif fault == "order":
        rows.reverse()
    else:
        del rows[1]["after_digest"]
    assert not _closed(rows, current=current)


def test_malformed_raw_json_cannot_disappear_from_the_recovery_check() -> None:
    assert not closed_observation(
        '{"broken":',
        since=START,
        now=START + timedelta(hours=8),
        anchor="original",
        current_digest="original",
        registry_path=Path("/checkout/config/alpha_registry.yaml"),
        root=Path("/checkout"),
    )
