"""``beidou research list``：列出已注册的策略。"""

from __future__ import annotations

import json

import click

from beidou_alpha.signals import SIGNALS
from beidou_cli import research


@research.command("list")
def research_list() -> None:
    """List available signals and their default parameters."""
    for spec in SIGNALS.values():
        click.echo(f"{spec.id}: {spec.description} (warmup {spec.warmup_bars} bars)")
        click.echo(f"    defaults: {json.dumps(spec.default_params)}")
