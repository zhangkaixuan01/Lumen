"""Renew an acquired generation lease until provider and commit cleanup finish."""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable


class NodeLease:
    def __init__(
        self, node_id: str, token: str, renew: Callable[..., Awaitable[bool]], release: Callable[..., Awaitable[object]]
    ) -> None:
        self.node_id = node_id
        self.token = token
        self.release = release
        self.renew = renew
        self.stop = asyncio.Event()
        self.lost = asyncio.Event()
        self.renewal = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=60.0)
            except TimeoutError:
                ok = False
                for attempt in range(2):
                    try:
                        ok = await self.renew(self.node_id, self.token, ttl_seconds=300)
                    except Exception:
                        ok = False
                    if ok or self.stop.is_set():
                        break
                    if attempt == 0:
                        try:
                            await asyncio.wait_for(self.stop.wait(), timeout=1.5)
                            return
                        except TimeoutError:
                            pass
                if self.stop.is_set():
                    return
                if not ok:
                    self.lost.set()
                    return

    async def close(self, *, unwinding_exc: bool) -> None:
        self.stop.set()
        self.renewal.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await self.renewal

        async def _release_lock_safe() -> None:
            try:
                await asyncio.wait_for(self.release(self.node_id, self.token), timeout=5.0)
            except Exception:
                pass

        cancelled_in_finally: asyncio.CancelledError | None = None
        try:
            await asyncio.shield(_release_lock_safe())
        except asyncio.CancelledError as c_fin:
            cancelled_in_finally = c_fin
        except Exception:
            pass
        if cancelled_in_finally is not None and not unwinding_exc:
            raise cancelled_in_finally
