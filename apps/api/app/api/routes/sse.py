"""SSE endpoint for real-time progress streaming."""

import asyncio
import json
import logging

from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from apps.api.app import access
from apps.api.app.api.dependencies import DbSession
from packages.loop_core.progress import emitter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/runs", tags=["sse"])


@router.get("/{run_id}/stream")
async def stream_progress(run_id: int, request: Request, db: DbSession):
    """SSE endpoint that streams real-time progress for a run."""

    engine = db.get_bind()
    db.rollback()

    async def event_generator():
        queue: asyncio.Queue = emitter.subscribe(run_id)
        try:
            # Send initial connected event
            yield {
                "event": "connected",
                "data": json.dumps({"run_id": run_id, "message": "SSE connection established"}),
            }

            while True:
                if await request.is_disconnected():
                    break

                try:
                    # Wait for next event with timeout
                    data = await asyncio.wait_for(queue.get(), timeout=5.0)
                    if not await run_in_threadpool(access.stream_allowed, engine, request):
                        break
                    yield {
                        "event": "progress",
                        "data": data,
                    }
                except TimeoutError:
                    if not await run_in_threadpool(access.stream_allowed, engine, request):
                        break
                    # Send heartbeat to keep connection alive
                    yield {
                        "event": "heartbeat",
                        "data": json.dumps({"run_id": run_id, "timestamp": ""}),
                    }
        finally:
            emitter.unsubscribe(run_id, queue)

    return EventSourceResponse(event_generator())
