from pathlib import Path

import pytest

from beidou_governance import promote


def test_a_gate_exception_never_publishes_the_candidate(tmp_path: Path) -> None:
    registry = tmp_path / "registry.yaml"
    registry.write_text("old: true\n")
    journal = tmp_path / "transactions.jsonl"

    def fails(path: Path) -> list[str]:
        assert path != registry and path.read_text() == "new: true\n"
        assert registry.read_text() == "old: true\n"
        raise OSError("gate read interrupted")

    with pytest.raises(OSError, match="gate read interrupted"):
        promote.apply(registry, "new: true\n", gate=fails, log_path=journal, candidate="example")
    assert registry.read_text() == "old: true\n"
    assert promote.read_log(journal) == []


def test_a_dead_writer_leaves_recoverable_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = tmp_path / "registry.yaml"
    registry.write_text("old: true\n")
    journal = tmp_path / "transactions.jsonl"
    append = promote._append

    def interrupted(_log: Path, _row: promote.Transaction) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(promote, "_append", interrupted)
    with pytest.raises(KeyboardInterrupt):
        promote.apply(registry, "new: true\n", gate=lambda _: [], log_path=journal, candidate="example")
    assert promote.pending_registry_change(registry).exists()
    monkeypatch.setattr(promote, "_append", append)
    tx = promote.apply(registry, "old: true\n", gate=lambda _: [], log_path=journal, candidate="recover")
    assert tx.action == promote.NOOP
    assert registry.read_text() == "old: true\n"
    assert not promote.pending_registry_change(registry).exists()
    assert promote.closed(promote.read_log(journal))
