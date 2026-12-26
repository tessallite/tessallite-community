"""Stop composing an HTTP response when its caller disconnects."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

from starlette.requests import Request
from starlette.responses import Response


T = TypeVar("T")


async def cancel_on_disconnect(
    work: Awaitable[T], disconnect: Awaitable[None],
) -> T | None:
    """Run an operation to completion or cancel it and drain its cleanup."""
    work_task = asyncio.ensure_future(work)
    watcher = asyncio.ensure_future(disconnect)
    try:
        await asyncio.wait((work_task, watcher), return_when=asyncio.FIRST_COMPLETED)
        if work_task.done():
            return work_task.result()
        watcher.result()
    finally:
        watcher.cancel()
        if not work_task.done():
            work_task.cancel()
        await asyncio.gather(work_task, watcher, return_exceptions=True)
    if not work_task.cancelled() and (error := work_task.exception()) is not None:
        raise error
    return None


async def run_until_disconnect(request: Request, response: Awaitable[Response]) -> Response:
    """Run response preparation with a disconnect watcher after the body is read."""
    async def wait_for_disconnect() -> None:
        if (await request.receive())["type"] != "http.disconnect":
            await asyncio.Event().wait()

    result = await cancel_on_disconnect(response, wait_for_disconnect())
    return result if result is not None else Response(status_code=499)
