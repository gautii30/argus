import asyncio
from typing import Any

import httpx


class BufferedTelemetryEmitter:
    """Bounded, non-blocking SDK telemetry buffer with explicit backpressure accounting."""

    def __init__(
        self, api_url: str, api_key: str, max_buffer: int = 1_000, batch_size: int = 50
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.batch_size = batch_size
        self.max_buffer = max_buffer
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=max_buffer)
        # Unsent batches wait here first; ingestion is idempotent by event_id, so a retry
        # after a partially accepted batch cannot duplicate stored events.
        self._retry: list[dict[str, Any]] = []
        self.dropped_events = 0
        self.failed_sends = 0
        self._task: asyncio.Task[None] | None = None

    def emit(self, event: dict[str, Any]) -> bool:
        try:
            self.queue.put_nowait(event)
            return True
        except asyncio.QueueFull:
            self.dropped_events += 1
            return False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    @property
    def pending_events(self) -> int:
        return len(self._retry) + self.queue.qsize()

    async def close(self) -> None:
        """Flush everything buffered; events still unsent after a failure are dropped."""
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        try:
            while self.pending_events:
                await self.flush()
        except httpx.HTTPError:
            self.dropped_events += self.pending_events
            self._retry.clear()
            while not self.queue.empty():
                self.queue.get_nowait()

    async def flush(self) -> None:
        batch = self._retry[: self.batch_size]
        del self._retry[: self.batch_size]
        while not self.queue.empty() and len(batch) < self.batch_size:
            batch.append(self.queue.get_nowait())
        if not batch:
            return
        try:
            await self._send(batch)
        except asyncio.CancelledError:
            # ``close()`` cancels the background loop, possibly mid-request. Keep the batch so
            # close() can flush it; if the server already accepted it, the resend is absorbed
            # by idempotent persistence. Without this the batch vanished uncounted.
            self._retry[:0] = batch
            raise
        except httpx.HTTPError:
            self.failed_sends += 1
            self._retry[:0] = batch
            overflow = len(self._retry) - self.max_buffer
            if overflow > 0:
                del self._retry[self.max_buffer :]
                self.dropped_events += overflow
            raise

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            try:
                await self.flush()
            except httpx.HTTPError:
                # Telemetry is best-effort and never alters the synchronous guard path.
                continue

    async def _send(self, batch: list[dict[str, Any]]) -> None:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(
                f"{self.api_url}/events/batch",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"events": batch},
            )
            response.raise_for_status()
