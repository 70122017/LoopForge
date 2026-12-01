"""SSE progress emitter for real-time Loop phase updates.

Allows the LoopRunner to broadcast phase changes to connected clients.
"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


class ProgressEvent:
    """A single progress event emitted during optimization."""

    def __init__(self, run_id: int, phase: str, message: str,
                 round_num: int = 0, max_rounds: int = 0,
                 tokens_consumed: int = 0, candidates_count: int = 0,
                 best_score: Optional[float] = None,
                 extra: Optional[dict] = None):
        self.run_id = run_id
        self.phase = phase
        self.message = message
        self.round_num = round_num
        self.max_rounds = max_rounds
        self.tokens_consumed = tokens_consumed
        self.candidates_count = candidates_count
        self.best_score = best_score
        self.timestamp = datetime.now().isoformat()
        self.extra = extra or {}

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "phase": self.phase,
            "message": self.message,
            "round_num": self.round_num,
            "max_rounds": self.max_rounds,
            "tokens_consumed": self.tokens_consumed,
            "candidates_count": self.candidates_count,
            "best_score": self.best_score,
            "timestamp": self.timestamp,
            "extra": self.extra,
        }


class ProgressEmitter:
    """Manages SSE subscribers and emits progress events.

    Thread-safe: uses asyncio.Queue per subscriber.
    """

    def __init__(self):
        self._subscribers: dict[int, list[asyncio.Queue]] = {}  # run_id -> list of queues

    def subscribe(self, run_id: int) -> asyncio.Queue:
        """Subscribe to progress events for a run. Returns an async queue."""
        queue: asyncio.Queue = asyncio.Queue()
        if run_id not in self._subscribers:
            self._subscribers[run_id] = []
        self._subscribers[run_id].append(queue)
        logger.info("Subscriber added for run %d (total: %d)", run_id, len(self._subscribers[run_id]))
        return queue

    def unsubscribe(self, run_id: int, queue: asyncio.Queue):
        """Remove a subscriber."""
        if run_id in self._subscribers:
            try:
                self._subscribers[run_id].remove(queue)
            except ValueError:
                pass
            if not self._subscribers[run_id]:
                del self._subscribers[run_id]

    async def emit(self, event: ProgressEvent):
        """Emit a progress event to all subscribers of this run."""
        queues = self._subscribers.get(event.run_id, [])
        data = json.dumps(event.to_dict(), ensure_ascii=False)
        dead_queues = []
        for q in queues:
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                dead_queues.append(q)
        for q in dead_queues:
            self.unsubscribe(event.run_id, q)

    async def emit_phase(self, run_id: int, phase: str, message: str, **kwargs):
        """Convenience method to emit a phase change event."""
        await self.emit(ProgressEvent(
            run_id=run_id, phase=phase, message=message, **kwargs
        ))


# Global singleton emitter
emitter = ProgressEmitter()