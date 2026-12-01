"""SSE endpoint for real-time progress streaming."""

import asyncio
import json
import logging

from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse

from packages.loop_core.progress import emitter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/runs", tags=["sse"])


@router.get("/{run_id}/stream")
async def stream_progress(run_id: int, request: Request):
    """SSE endpoint that streams real-time progress for a run."""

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
                    data = await asyncio.wait_for(queue.get(), timeout=30.0)
                    yield {
                        "event": "progress",
                        "data": data,
                    }
                except asyncio.TimeoutError:
                    # Send heartbeat to keep connection alive
                    yield {
                        "event": "heartbeat",
                        "data": json.dumps({"run_id": run_id, "timestamp": ""}),
                    }
        finally:
            emitter.unsubscribe(run_id, queue)

    return EventSourceResponse(event_generator())