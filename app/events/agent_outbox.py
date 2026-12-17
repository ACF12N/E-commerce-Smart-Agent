"""Agent-side outbox: durable emission + asynchronous RabbitMQ publisher (P0-4).

Mirrors the Java commerce outbox pattern on the same RabbitMQ broker: the
event row is written in the same transaction as the business transition
(return-to-agent), then a background loop publishes it. Delivery is
at-least-once; the QA consumer deduplicates through the existing inbox.
"""
import asyncio
import logging
import uuid
from datetime import datetime, timezone

from kombu import Connection, Exchange, Producer
from sqlmodel import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models.qa import AgentOutboxEvent

LOGGER = logging.getLogger(__name__)

SUPPORT_EXCHANGE = "agent.support.events"
HANDOFF_RETURNED = "support.handoff_returned"


def queue_handoff_returned(session, thread_id: str, admin_id: int, trace_id: str | None = None) -> str:
    """Add a durable outbox row inside the caller's open transaction.

    The caller must commit; if the transition rolls back, the event vanishes
    with it. No network IO happens here.
    """
    event_id = str(uuid.uuid4())
    occurred = datetime.now(timezone.utc)
    payload = {
        "eventId": event_id,
        "eventType": HANDOFF_RETURNED,
        "schemaVersion": 1,
        "aggregateId": thread_id,
        "occurredAt": occurred.isoformat(),
        "returnedBy": admin_id,
    }
    if trace_id:
        payload["traceId"] = trace_id
    session.add(AgentOutboxEvent(
        event_id=event_id, event_type=HANDOFF_RETURNED, schema_version=1,
        aggregate_id=thread_id, trace_id=trace_id, payload=payload,
        occurred_at=occurred.replace(tzinfo=None),
    ))
    return event_id


def _publish_batch(rows) -> set[str]:
    """Synchronous kombu publish of one locked batch; returns published event ids."""
    published: set[str] = set()
    exchange = Exchange(SUPPORT_EXCHANGE, type="topic", durable=True)
    with Connection(settings.RABBITMQ_URL) as connection:
        producer = Producer(connection, exchange=exchange, routing_key=HANDOFF_RETURNED)
        for row in rows:
            try:
                producer.publish(row.payload, declare=[exchange], retry=True,
                                 retry_policy={"max_retries": 2, "interval_start": 0.2})
                published.add(row.event_id)
            except Exception:
                # Never log the payload; it may contain conversation identifiers.
                LOGGER.warning("Agent outbox publish failed for event %s", row.event_id)
    return published


async def publish_pending_events() -> None:
    """Background loop: publish unpublished rows, mark them, retry on failure.

    Rows stay locked (skip_locked) until the batch commits. A publish that
    succeeds but whose commit fails is republished later; the QA inbox makes
    the duplicate harmless.
    """
    while True:
        try:
            async with async_session_maker() as session:
                rows = (await session.exec(
                    select(AgentOutboxEvent)
                    .where(AgentOutboxEvent.published_at.is_(None))  # type: ignore
                    .order_by(AgentOutboxEvent.id)  # type: ignore
                    .limit(20)
                    .with_for_update(skip_locked=True)
                )).all()
                if rows:
                    published = await asyncio.to_thread(_publish_batch, rows)
                    now = datetime.now(timezone.utc).replace(tzinfo=None)
                    for row in rows:
                        row.publish_attempts += 1
                        if row.event_id in published:
                            row.published_at = now
                    await session.commit()
        except Exception:
            LOGGER.exception("Agent outbox publisher loop failed")
        await asyncio.sleep(2)