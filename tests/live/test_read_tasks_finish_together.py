import asyncio

import pytest

from beidou_shared.async_reads import gather_reads


@pytest.mark.parametrize("cancel_parent", [False, True])
async def test_a_failed_or_cancelled_read_cleans_up_its_siblings(cancel_parent: bool) -> None:
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def waiting() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def failing() -> None:
        await entered.wait()
        raise RuntimeError("read failed")

    task = asyncio.create_task(gather_reads(waiting(), waiting() if cancel_parent else failing()))
    await entered.wait()
    if cancel_parent:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel_parent else RuntimeError):
        await task
    assert cleaned.is_set()
