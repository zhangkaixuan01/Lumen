import asyncio
import os
import sys
import time
import uuid
from types import SimpleNamespace

import pytest
from arq import Retry
from redis.asyncio import Redis

from app.services import timeline_jobs as tj
from app.storage.media import upload_media_file


async def test_upload_reopens_file_for_retries_and_settles_before_delete(tmp_path):
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"abc")
    calls = []
    started = asyncio.Event()

    async def upload(stream, **kw):
        assert stream.read(1) == b"a" and kw["size"] == 3
        calls.append("put")
        if len(calls) == 1:
            raise TimeoutError()
        started.set()
        await asyncio.sleep(0.02)
        assert not stream.closed
        calls.append("finished")

    async def delete(key):
        calls.append(key)

    store = SimpleNamespace(put_file=upload, delete=delete)
    task = asyncio.create_task(upload_media_file(store, path, object_key="unique", content_type="video/mp4"))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["put", "put", "finished", "unique"]


@pytest.mark.skipif(os.getenv("LUMEN_TEST_POSTGRES") != "1", reason="needs isolated Redis")
async def test_real_process_crash_duplicate_delivery_and_backpressure(monkeypatch):
    settings = tj.get_settings()
    assert settings.app_env == "test"
    monkeypatch.setattr(settings, "timeline_max_concurrent_jobs", 1)
    redis = Redis.from_url(settings.redis_url)
    monkeypatch.setattr(tj, "_get_redis", lambda: redis)
    monkeypatch.setattr(tj, "publish_timeline_job_progress", lambda *a: asyncio.sleep(0))
    states = []
    for _ in range(2):
        jid = uuid.uuid4().hex
        state = dict(job_id=jid, user_id=jid, canvas_id="test", kind="render", quality="final", status="queued")
        await tj.save_timeline_job_state(state, publish=False)
        assert await tj.acquire_user_job_slot(jid, "final", jid)
        states.append(state)
    first, second = states
    jid = first["job_id"]
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """
import asyncio,sys
from app.services import timeline_jobs as tj
@tj._supervise_media_job
async def work(ctx,jid):
    print('started',flush=True)
    await asyncio.sleep(60)
asyncio.run(work({},sys.argv[1]))
""",
        jid,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(proc.stdout.readline(), 20) == b"started\n"
        assert not await tj._claim_job(first)
        with pytest.raises(Retry):
            await tj._claim_job(second)
        assert (await tj.get_timeline_job_state(second["job_id"]))["status"] == "queued"
        proc.kill()
        await proc.wait()
        # Advance just the failed job's heartbeat deadline rather than sleeping 100 seconds.
        await redis.zadd(tj.JOB_DEADLINES, {jid: time.time() - 1})
        await tj.recover_stale_timeline_jobs()
        assert not await redis.get(tj.user_slot_key(jid, "final"))
        late = await tj.save_timeline_job_state({**first, "status": "running"})
        assert late["status"] == "failed"
        assert await tj._claim_job(second)
        await tj._require_live_job(second)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        for st in states:
            key = st["job_id"]
            await redis.delete(tj.job_state_key(key), tj.user_slot_key(key, "final"))
            await redis.zrem(tj.JOB_DEADLINES, key)
            await redis.zrem(tj.ACTIVE_MEDIA, key)
        await redis.aclose()


@pytest.mark.parametrize("transient", [True, False])
async def test_tos_upload_retries_only_transient_errors(tmp_path, transient):
    from app.core.config import Settings
    from app.storage.tos import VolcengineTOSProvider

    store = VolcengineTOSProvider(Settings(tos_bucket="test", tos_endpoint="storage.invalid"))
    calls = []

    class UploadError(Exception):
        status_code = 503 if transient else 403

    def put(bucket, key, content, content_length, content_type):
        assert not isinstance(content, bytes)
        assert content.read(2) == b"ab" and content_length == 3
        calls.append(key)
        if len(calls) == 1:
            raise UploadError()
        assert content.read(1) == b"c"

    store._client = SimpleNamespace(put_object=put, delete_object=lambda b, k: calls.append("deleted"))
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"abc")
    upload = upload_media_file(store, path, object_key="unique", content_type="video/mp4")
    if transient:
        assert (await upload).size == 3
        assert calls == ["unique", "unique"]
    else:
        with pytest.raises(UploadError):
            await upload
        assert calls == ["unique", "deleted"]


async def test_timeline_sources_stream_through_authorized_cloud_path(tmp_path, monkeypatch):
    import io

    from app.core.config import Settings
    from app.services.image_studio import load_studio_media_to_path
    from app.storage.tos import VolcengineTOSProvider

    store = VolcengineTOSProvider(
        Settings(storage_local_root=str(tmp_path / "local"), tos_bucket="test", tos_endpoint="storage.invalid")
    )
    calls = []

    def download(bucket, key):
        calls.append(key)
        return io.BytesIO(b"v" * 131072)

    store._client = SimpleNamespace(get_object=download)
    monkeypatch.setattr(store, "get_bytes", lambda *a, **k: pytest.fail("buffered download"))

    async def source(auth, limit):
        return await load_studio_media_to_path(
            "",
            tmp_path / "input",
            storage=store,
            object_key="canvas/abc/src.mp4",
            authorized_internal=auth,
            max_bytes=limit,
        )

    with pytest.raises(ValueError):
        await source(False, 200000)
    assert not calls
    with pytest.raises(ValueError):
        await source(True, 110000)
    path = await source(True, 200000)
    assert path.stat().st_size == 131072 and path.suffix == ".mp4"


async def test_mirrored_upload_rewinds_same_spool_and_key():
    import io

    from app.storage.media import upload_media_spool

    seen = []

    async def upload(stream, **kwargs):
        seen.append((stream.read(), kwargs["object_key"]))
        if len(seen) == 1:
            raise TimeoutError()
        return "done"

    with io.BytesIO(b"abc") as spool:
        spool.seek(3)
        assert (
            await upload_media_spool(
                SimpleNamespace(put_file=upload), spool, object_key="unique", content_type="video/mp4", size=3
            )
            == "done"
        )
    assert seen == [(b"abc", "unique")] * 2
