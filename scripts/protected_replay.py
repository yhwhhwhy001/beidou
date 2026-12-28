"""Isolated Paper execution using a file-based or mock conditional order book."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_live.conditional_orders import TestnetStopBook
from beidou_live.engine import CONTINUOUS_PAPER_GATE
from beidou_live.protected_execution import ProtectedExecution
from beidou_live.protection import Protection, ProtectionBlocked, Stop
from beidou_live.state import StateStore


class LocalBook:
    """Independent simulated exchange state survives a restart."""

    def __init__(self, path: Path):
        self.path = path

    async def read(self) -> list[Stop]:
        return [Stop(**s) for s in json.loads(self.path.read_bytes())] if self.path.exists() else []

    async def create(self, stop: Stop) -> None:
        rows = await self.read()
        if any(x.symbol == stop.symbol for x in rows):
            raise ProtectionBlocked("duplicate create")
        StateStore._atomic_write(self.path, json.dumps([asdict(s) for s in [*rows, stop]]))

    async def cancel(self, stop: Stop) -> None:
        rows = await self.read()
        rows.remove(stop)
        StateStore._atomic_write(self.path, json.dumps([asdict(s) for s in rows]))


class ProtectedReplay(ProtectedExecution):
    def __init__(self, *args: Any, native_transport: httpx.MockTransport | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        if self.config.account_gate != CONTINUOUS_PAPER_GATE:
            raise ValueError("only continuous Paper")
        base = self.store.directory
        self._native_client = None
        if native_transport is not None:
            if type(native_transport) is not httpx.MockTransport:
                raise ValueError("conditional interface rehearsal requires a local mock transport")
            self._native_client = BinanceRestClient(
                "https://demo-fapi.binance.com",
                "fixture",
                "fixture",
                max_retries=0,
                trust_env=False,
                transport=native_transport,
            )
            self._native_book = TestnetStopBook(self._native_client)
        self.protection = Protection(
            base / "stop-journal.json", self._native_book or LocalBook(base / "paper-stops.json")
        )

    async def close_protection_transport(self) -> None:
        if self._native_client is not None:
            await self._native_client.aclose()
