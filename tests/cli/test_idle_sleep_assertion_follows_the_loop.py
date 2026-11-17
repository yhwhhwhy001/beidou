"""Exercise each launcher's assertion block with a local executable stub."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("launcher", ["run_live.sh", "run_paper_l3.sh"])
def test_the_idle_sleep_assertion_watches_the_pid_preserved_by_exec(tmp_path: Path, launcher: str) -> None:
    source = (ROOT / "deploy" / launcher).read_text()
    start = source.index("if [ -x /usr/bin/caffeinate ]; then")
    end = source.index("\nfi", start) + len("\nfi")
    assertion = source[start:end]
    arguments = tmp_path / "assertion-arguments"
    caffeinate = tmp_path / "caffeinate"
    caffeinate.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > "{arguments}"\n')
    caffeinate.chmod(0o755)
    loop = tmp_path / "loop"
    loop.write_text('#!/bin/bash\nwhile [ ! -s "$1" ]; do sleep 0.01; done\nprintf "%s\\n" "$$"\n')
    loop.chmod(0o755)
    script = tmp_path / "launcher"
    script.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        + assertion.replace("/usr/bin/caffeinate", str(caffeinate))
        + f'\nexec "{loop}" "{arguments}"\n'
    )

    result = subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True, check=False, timeout=10)

    assert result.returncode == 0, result.stderr
    assert arguments.read_text().splitlines() == ["-i", "-w", result.stdout.strip()]
