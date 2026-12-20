"""Per-space SSE activity feed broker and persistence helper (0-LLM)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.platform.models import ActivityEvent

VALID_SEVERITIES = frozenset({"info", "success", "warn", "error"})
DEFAULT_QUEUE_MAXSIZE = 256


class EventBroker:
    """Thread-safe and asyncio-safe per-space pub-sub broker for SSE clients."""

    def __init__(self, *, max_queue_size: int = DEFAULT_QUEUE_MAXSIZE) -> None:
        self._max_queue_size = max(1, int(max_queue_size))
        self._lock = threading.Lock()
        self._subscribers: dict[
            UUID, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]
        ] = {}

    @staticmethod
    def _enqueue_drop_oldest(
        queue: asyncio.Queue[dict[str, Any]], event: dict[str, Any]
    ) -> None:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def publish_sync(self, space_id: UUID, event: dict[str, Any]) -> None:
        """Publish an event to all subscribers for ``space_id`` from sync or async code."""
        with self._lock:
            targets = list(self._subscribers.get(space_id, ()))

        if not targets:
            return

        stale: list[
            tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]
        ] = []
        for loop, queue in targets:
            if loop.is_closed():
                stale.append((loop, queue))
                continue
            try:
                loop.call_soon_threadsafe(self._enqueue_drop_oldest, queue, event)
            except RuntimeError:
                stale.append((loop, queue))

        if stale:
            with self._lock:
                bucket = self._subscribers.get(space_id)
                if bucket is not None:
                    for item in stale:
                        bucket.discard(item)
                    if not bucket:
                        self._subscribers.pop(space_id, None)

    async def subscribe(self, space_id: UUID) -> AsyncIterator[dict[str, Any]]:
        """Yield published events for ``space_id`` until the subscriber cancels."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=self._max_queue_size
        )
        entry = (loop, queue)
        with self._lock:
            self._subscribers.setdefault(space_id, set()).add(entry)
        try:
            while True:
                item = await queue.get()
                yield item
        finally:
            with self._lock:
                bucket = self._subscribers.get(space_id)
                if bucket is not None:
                    bucket.discard(entry)
                    if not bucket:
                        self._subscribers.pop(space_id, None)


event_broker = EventBroker()

_PENDING_ACTIVITY_EVENTS = "_pending_activity_events"


@event.listens_for(Session, "after_commit")
def _publish_committed_activity(session: Session) -> None:
    pending = session.info.get(_PENDING_ACTIVITY_EVENTS, {})
    nested = session.get_nested_transaction()
    transaction = nested or session.get_transaction()
    events = pending.pop(transaction, [])
    if nested is not None:
        if events:
            pending.setdefault(nested.parent, []).extend(events)
        return
    for space_id, payload in events:
        event_broker.publish_sync(space_id, payload)


@event.listens_for(Session, "after_transaction_end")
def _discard_uncommitted_activity(session: Session, transaction: Any) -> None:
    pending = session.info.get(_PENDING_ACTIVITY_EVENTS)
    if pending is not None:
        pending.pop(transaction, None)
        if not pending:
            session.info.pop(_PENDING_ACTIVITY_EVENTS, None)


def serialize_activity(row: ActivityEvent) -> dict[str, Any]:
    """Serialize an ``ActivityEvent`` ORM row into a JSON-safe dictionary."""
    return {
        "id": str(row.id),
        "space_id": str(row.space_id),
        "op_slug": row.op_slug,
        "actor_name": row.actor_name,
        "kind": row.kind,
        "severity": row.severity,
        "summary": row.summary,
        "payload": dict(row.payload_json or {}),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def emit_activity(
    session: Session,
    *,
    space_id: UUID,
    op_slug: str | None = None,
    actor_name: str = "system",
    kind: str,
    severity: str = "info",
    summary: str,
    payload: dict[str, Any] | None = None,
) -> ActivityEvent:
    """Persist an activity event, flush it, and fan it out to SSE subscribers."""
    safe_severity = severity if severity in VALID_SEVERITIES else "info"
    row = ActivityEvent(
        space_id=space_id,
        op_slug=op_slug[:80] if op_slug else None,
        actor_name=(actor_name or "system")[:80],
        kind=kind[:48],
        severity=safe_severity,
        summary=(summary or "")[:500],
        payload_json=dict(payload or {}),
    )
    session.add(row)
    session.flush()
    tx = session.get_nested_transaction() or session.get_transaction()
    pending = session.info.setdefault(_PENDING_ACTIVITY_EVENTS, {})
    pending.setdefault(tx, []).append((space_id, serialize_activity(row)))
    return row
