from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from beidou_data.archive import ArchiveClient, Month
from beidou_data.binance_public import PublicClient, is_invalid_symbol, klines_to_frame
from beidou_data.store import KlineStore
from beidou_data.sync import sync_klines


@pytest.mark.parametrize("code,not_listed", [(-1121, True), (-1122, False), (-1100, False), (-11210, False)])
def test_futures_tail_preserves_history_and_only_classifies_an_unlisted_symbol(
    tmp_path: Path, code: int, not_listed: bool
) -> None:
    store = KlineStore(tmp_path)
    start = Month(2026, 5).start_ms()
    store.append("SXPUSDT", "1h", klines_to_frame([[start, 1, 1, 1, 1, 1, start + 3_599_999, 1, 1, 1, 1]]))
    before = store.load("SXPUSDT", "1h")
    with PublicClient(max_retries=0) as public, ArchiveClient() as archive:
        public._client.close()
        public._client = httpx.Client(
            base_url=public.base_url,
            transport=httpx.MockTransport(lambda request: httpx.Response(400, json={"code": code})),
        )
        archive._client.close()
        archive._client = httpx.Client(
            base_url="https://data.binance.vision",
            transport=httpx.MockTransport(lambda request: httpx.Response(404)),
        )
        report = sync_klines(
            "SXPUSDT",
            "1h",
            history_start=Month(2026, 5),
            store=store,
            archive=archive,
            public=public,
            now_ms=Month(2026, 11).start_ms(),
        )
    assert report.not_listed is not_listed
    assert (not report.errors) is not_listed
    assert store.load("SXPUSDT", "1h").equals(before)


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (400, '{\n"code":\n-1121\n}', True),
        (400, '{"code":-11210}', False),
        (400, "[]", False),
        (500, '{"code":-1121}', False),
    ],
)
def test_invalid_symbol_requires_the_exact_error_code(status: int, body: str, expected: bool) -> None:
    request = httpx.Request("GET", "https://fapi.binance.com/fapi/v1/klines")
    response = httpx.Response(status, text=body, request=request)
    error = httpx.HTTPStatusError("failure", request=request, response=response)
    assert is_invalid_symbol(error) is expected
