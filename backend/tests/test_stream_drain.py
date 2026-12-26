import asyncio
import os
import signal
import socket
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.core.stream_drain import drainable_events, watch_drain_file


@pytest.mark.asyncio
async def test_pending_read_is_released_and_drain_is_shared(tmp_path, monkeypatch):
    marker = tmp_path / "drain"
    monkeypatch.setenv("LUMEN_DRAIN_FILE", str(marker))
    closed = []

    async def source():
        try:
            yield "id: 3\n\n"
            await asyncio.Event().wait()
        finally:
            closed.append(1)

    app = FastAPI()
    request = SimpleNamespace(app=app)
    async with watch_drain_file(app):
        streams = [drainable_events(request, source()) for _ in range(2)]
        for stream in streams:
            assert await anext(stream) == "id: 3\n\n"
        pending = [asyncio.create_task(anext(stream, None)) for stream in streams]
        await asyncio.sleep(0)
        pending[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending[0]
        assert not app.state.stream_drain.done()
        marker.touch()
        assert await asyncio.wait_for(pending[1], 3) is None
        assert await anext(drainable_events(request, source()), None) is None
        assert len(closed) == 2


@pytest.mark.skipif(os.name != "posix", reason="pass_fds and SIGTERM")
def test_uvicorn_drains_open_stream_before_terminating(tmp_path):
    marker = tmp_path / "drain"
    (tmp_path / "stream_probe.py").write_text(
        """import asyncio
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from app.core.stream_drain import drainable_events, watch_drain_file

app = FastAPI(lifespan=watch_drain_file)

@app.get("/")
async def stream(request: Request):
    async def idle():
        yield ": connected\\n\\n"
        await asyncio.Event().wait()
    return StreamingResponse(drainable_events(request, idle()), media_type="text/event-stream")
"""
    )
    with socket.socket() as sock, httpx.Client(timeout=8, trust_env=False) as client:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "stream_probe:app",
            "--app-dir",
            str(tmp_path),
            "--fd",
            str(sock.fileno()),
        ]
        env = {**os.environ, "LUMEN_DRAIN_FILE": str(marker), "UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN": "20"}
        proc = subprocess.Popen(cmd, env=env, pass_fds=[sock.fileno()])
        try:
            with client.stream("GET", f"http://127.0.0.1:{sock.getsockname()[1]}/") as res:
                chunks = res.iter_text()
                assert next(chunks).startswith(": connected")
                marker.touch()
                proc.terminate()
                assert not list(chunks)
                assert proc.wait(8) in (0, -signal.SIGTERM)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
