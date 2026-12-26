"""Demo starts with strict evidence checks and launchd's system bash."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "deploy" / "run_live.sh"
BASH = Path("/bin/bash")

#: `"${NAME[@]}"` not directly inside a `${NAME[@]+...}` guard.
UNGUARDED = re.compile(r'(?<!\+)"\$\{\w+\[@\]\}"')


def _code_lines(path: Path) -> list[tuple[int, str]]:
    """Skip comments when checking shell expansions."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [(number, line) for number, line in enumerate(lines, 1) if not line.lstrip().startswith("#")]


def test_the_text_check_catches_the_form_that_failed() -> None:
    assert UNGUARDED.search('exec beidou live run --armed "${OPTIONS[@]}" "$@"')
    assert not UNGUARDED.search('exec beidou live run --armed ${OPTIONS[@]+"${OPTIONS[@]}"} "$@"')


def test_no_deploy_script_expands_an_array_bash_32_cannot() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path in sorted((ROOT / "deploy").glob("*.sh"))
        for number, line in _code_lines(path)
        if UNGUARDED.search(line)
    ]
    assert not offenders, (
        f"{offenders}: launchd runs these with macOS /bin/bash 3.2.57, where an empty array under `set -u` "
        'is an unbound variable.  Write ${NAME[@]+"${NAME[@]}"} instead.'
    )


@pytest.mark.parametrize("extra", [[], ["--cycles", "1"], ["--state-dir", "path with spaces"]])
def test_demo_launcher_never_adds_an_evidence_bypass(tmp_path: Path, extra: list[str]) -> None:
    source = LAUNCHER.read_text(encoding="utf-8")
    assert "--allow-unvalidated" not in source
    script = tmp_path / "deploy" / LAUNCHER.name
    script.parent.mkdir()
    script.write_text(
        'export HOME="$PWD/home"\n' + source.replace("/usr/bin/caffeinate", "/nonexistent/caffeinate"),
        encoding="utf-8",
    )
    stub = tmp_path / ".venv" / "bin" / "beidou"
    stub.parent.mkdir(parents=True)
    stub.write_text(
        """#!/bin/bash
printf '%s\\n' "$@"
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    result = subprocess.run(
        [str(BASH), str(script), *extra],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "BEIDOU_BINANCE_API_KEY": "stub", "BEIDOU_BINANCE_API_SECRET": "stub"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        "live",
        "run",
        "--profile",
        "config/live.demo.yaml",
        "--immediate",
        "--armed",
        *extra,
    ]
