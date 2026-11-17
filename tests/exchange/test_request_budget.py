import asyncio

import httpx
import pytest

from beidou_data.binance_public import AsyncPublicClient
from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_shared.submission import checked_submission, read_budget, submission_check


async def test_each_safe_post_retry_checks_the_submission_window() -> None:
    attempts = 0

    async def unavailable(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("proxy unavailable", request=request)

    def check() -> None:
        if attempts:
            raise TimeoutError("submission window expired")

    client = BinanceRestClient(
        "https://demo-fapi.binance.com",
        "fixture-key",
        "fixture-secret",
        transport=httpx.MockTransport(unavailable),
        max_retries=1,
    )
    try:
        with checked_submission(check), pytest.raises(TimeoutError):
            await client.post("/fapi/v1/order", {"symbol": "BTCUSDT"})
        assert attempts == 1
        assert submission_check.get() is None
    finally:
        await client.aclose()


@pytest.mark.parametrize("public", [False, True])
async def test_read_budget_covers_long_retry_after(public: bool) -> None:
    async def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "3600"}, json={"code": -1003}, request=request)

    if public:
        client = AsyncPublicClient()
        await client._client.aclose()
        client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(limited))
    else:
        client = BinanceRestClient(
            "https://demo-fapi.binance.com",
            "fixture-key",
            "fixture-secret",
            transport=httpx.MockTransport(limited),
        )
    try:
        with read_budget(0.01), pytest.raises(TimeoutError):
            await client.get("/fapi/v1/time")
    finally:
        await client.aclose()


async def test_nested_reconciliation_budget_restores_the_expired_cycle_budget() -> None:
    async def answer() -> int:
        await asyncio.sleep(0)
        return 1

    from beidou_shared.submission import bounded_read

    with read_budget(0):
        with read_budget(None):
            assert await bounded_read(answer()) == 1
        with pytest.raises(TimeoutError):
            await bounded_read(answer())
