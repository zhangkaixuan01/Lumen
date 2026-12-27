"""Bootstrap preserves a running task's clock, not the time an observer joined."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models import Base
from app.models.canvas import Canvas, CanvasNode
from app.models.direct_job import DirectJob
from app.models.task import AgentRun, TaskItem
from app.services.runtime_snapshot import build_canvas_runtime_snapshot


@pytest.mark.asyncio
async def test_bootstrap_generation_clocks_and_public_progress() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    started = datetime(2026, 12, 27, 4, 4, 53, tzinfo=UTC)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            canvas = Canvas(title="Progress", nodes=[])
            db.add(canvas)
            await db.flush()
            run = AgentRun(canvas_id=canvas.id, status="waiting_generation", goal="render")
            db.add(run)
            for modality in ("agent", "manual", "finished"):
                canvas.nodes.append(CanvasNode(id=modality, node_type="video", title=modality, status="generating"))
            await db.flush()
            for status in ("running", "pending", "completed", "ready"):
                db.add(
                    TaskItem(
                        title=status,
                        run_id=run.id,
                        canvas_id=canvas.id,
                        assigned_agent="video_agent",
                        target_node_id="agent" if status == "running" else None,
                        instruction="render",
                        status=status,
                        progress=31 if status == "running" else 0,
                        result_payload={
                            "stage": "渲染",
                            "status_message": "云端处理中",
                            "started_at": started.isoformat(),
                            "provider_task_id": "not-public",
                        }
                        if status != "ready"
                        else {},
                    )
                )
            for node_id, status in [("manual", "running"), ("finished", "completed")]:
                db.add(
                    DirectJob(
                        node_id=node_id,
                        user_id="u",
                        request_id=node_id,
                        status=status,
                        payload_hash="a",
                        input_hash="b",
                        created_at=started,
                        deadline=started + timedelta(hours=1),
                    )
                )
            await db.commit()
            snapshot = await build_canvas_runtime_snapshot(
                db,
                canvas,
                graph_preloaded=True,
                pre_captured_stream_id="1-0",
                preloaded_perm_meta={
                    "owner_id": "u",
                    "owner_name": "User",
                    "can_edit": True,
                    "access_role": "owner",
                    "pending_request_id": None,
                },
            )
            tasks = {t["status"]: t for t in snapshot["tasks"]}
            assert tasks["running"]["started_at"] == started.isoformat()
            assert tasks["running"]["stage"] == "渲染"
            assert tasks["running"]["status_message"] == "云端处理中"
            assert tasks["running"]["progress"] == 31
            assert "provider_task_id" not in tasks["running"]
            for status in ("pending", "ready", "completed"):
                assert not {"started_at", "stage", "status_message"}.intersection(tasks[status])
            assert snapshot["direct_started_at_by_node"] == {"manual": started.isoformat()}
            assert not db.dirty
    finally:
        await engine.dispose()
