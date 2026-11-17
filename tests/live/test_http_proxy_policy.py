from pathlib import Path

import pytest

from beidou_data.binance_public import AsyncPublicClient, PublicClient
from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_live.config import build_market_data, build_venue, load_profile


async def test_clients_support_an_explicit_environment_proxy_policy() -> None:
    with PublicClient(trust_env=False) as public:
        assert public._client._trust_env is False
    public_async = AsyncPublicClient(trust_env=False)
    signed = BinanceRestClient("https://demo-fapi.binance.com", "fixture-key", "fixture-secret", trust_env=False)
    try:
        assert public_async._client._trust_env is False
        assert signed._client._trust_env is False
    finally:
        await public_async.aclose()
        await signed.aclose()


async def test_live_factories_forward_the_profile_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = load_profile("config/live.demo.yaml")
    profile["venue"]["trust_env"] = False
    profile["market_data"]["trust_env"] = False
    monkeypatch.setenv(profile["venue"]["api_key_env"], "fixture-key")
    monkeypatch.setenv(profile["venue"]["api_secret_env"], "fixture-secret")
    market = build_market_data(profile)
    venue = build_venue(profile, tmp_path / "KILL_SWITCH")
    try:
        assert market._client._client._trust_env is False
        assert venue._client._client._trust_env is False
    finally:
        await market.aclose()
        await venue.aclose()


def test_invalid_profile_proxy_policy_is_rejected() -> None:
    profile = load_profile("config/live.demo.yaml")
    profile["market_data"]["trust_env"] = "false"
    with pytest.raises(ValueError, match="trust_env"):
        build_market_data(profile)
