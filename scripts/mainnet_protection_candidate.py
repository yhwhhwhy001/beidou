"""Fixture-only construction for the production protected engine."""

from typing import Any

import httpx

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_exchange.guard import MainnetRelease, WriteGuard
from beidou_live.engine import LiveConfig
from beidou_live.mainnet_protection import MAINNET, MainnetProtectedEngine
from beidou_live.mainnet_protection import ProtectionPolicy as ProtectionPolicy


class MainnetProtectionCandidate(MainnetProtectedEngine):
    def __init__(
        self, config: LiveConfig, *, release: MainnetRelease, transport: httpx.MockTransport, **kwargs: Any
    ) -> None:
        if type(transport) is not httpx.MockTransport:
            raise ValueError("the rehearsal requires local mock transport")
        guard = WriteGuard(MAINNET, (config.kill_switch_path, *config.kill_switch_paths), mainnet=release)
        self._client = BinanceRestClient(
            MAINNET, "fixture", "fixture", guard=guard, max_retries=0, trust_env=False, transport=transport
        )
        super().__init__(config, venue=BinanceUsdmVenue(self._client), **kwargs)

    async def close_protection_transport(self) -> None:
        await self._client.aclose()
