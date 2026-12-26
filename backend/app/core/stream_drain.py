"""End long-lived SSE responses before ASGI lifespan shutdown begins."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request


@asynccontextmanager
async def watch_drain_file(app: FastAPI) -> AsyncIterator[None]:
    # systemd touches one runtime file for all workers before sending SIGTERM.
    # Lifespan teardown alone is too late: Uvicorn waits for HTTP streams first.
    name = os.environ.get("LUMEN_DRAIN_FILE")
    if not name:
        yield
        return
    path = Path(name)

    async def watch() -> None:
        while not path.exists():
            await asyncio.sleep(0.5)

    watcher = asyncio.create_task(watch())
    app.state.stream_drain = watcher
    try:
        yield
    finally:
        del app.state.stream_drain
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def drainable_events(request: Request, source: AsyncGenerator[str, None]) -> AsyncIterator[str]:
    state = getattr(getattr(request, "app", None), "state", None)
    watcher = getattr(state, "stream_drain", None)
    if watcher is None:
        return source

    async def events() -> AsyncIterator[str]:
        async with aclosing(source):
            while not watcher.done():
                item = asyncio.create_task(anext(source))
                try:
                    await asyncio.wait((item, watcher), return_when=asyncio.FIRST_COMPLETED)
                    if watcher.done():
                        return
                    try:
                        data = item.result()
                    except StopAsyncIteration:
                        return
                finally:
                    if not item.done():
                        item.cancel()
                    await asyncio.gather(item, return_exceptions=True)
                yield data

    return events()
