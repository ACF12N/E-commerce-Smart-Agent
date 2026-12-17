"""RabbitMQ worker: support.handoff_returned events -> QA reviews (P0-4).

Runs as its own process (``python -m app.qa.worker``), separate from the
customer-support runtime. Delivery semantics mirror the commerce consumer:
ack only after a committed inbox+review transaction, malformed events to the
dead-letter queue, transient persistence failures requeued. The inbox's
unique event_id makes redelivery idempotent.
"""
import asyncio
import json
import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from kombu import Connection, Consumer, Exchange, Queue
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, UUID4
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models.inbox import InboxEvent
from app.models.qa import QaReview
from app.qa.agent import review_thread

LOGGER = logging.getLogger(__name__)

QA_EXCHANGE = "agent.support.events"
QA_QUEUE = "agent.qa.tasks"
QA_DLQ = "agent.qa.tasks.dlq"


class HandoffReturnedEnvelope(BaseModel):
    """Strict envelope validation before an event can trigger a review."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    event_id: UUID4 = Field(validation_alias=AliasChoices("eventId", "event_id"), serialization_alias="eventId")
    event_type: Literal["support.handoff_returned"] = Field(
        validation_alias=AliasChoices("eventType", "event_type"), serialization_alias="eventType"
    )
    schema_version: Annotated[int, Field(ge=1, le=1)] = Field(
        validation_alias=AliasChoices("schemaVersion", "schema_version"), serialization_alias="schemaVersion"
    )
    aggregate_id: Annotated[str, Field(min_length=1, max_length=128)] = Field(
        validation_alias=AliasChoices("aggregateId", "aggregate_id"), serialization_alias="aggregateId"
    )
    trace_id: UUID4 | None = Field(default=None, validation_alias=AliasChoices("traceId", "trace_id"), serialization_alias="traceId")
    occurred_at: datetime = Field(validation_alias=AliasChoices("occurredAt", "occurred_at"), serialization_alias="occurredAt")
    returned_by: Annotated[int, Field(gt=0)] = Field(
        validation_alias=AliasChoices("returnedBy", "returned_by"), serialization_alias="returnedBy"
    )


def validate_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    event = HandoffReturnedEnvelope.model_validate(payload)
    return event.model_dump(by_alias=True, mode="json", exclude_none=True)


async def _already_processed(event_id: str) -> bool:
    async with async_session_maker() as session:
        existing = await session.exec(select(InboxEvent).where(InboxEvent.event_id == event_id))
        return existing.first() is not None


async def process_event(payload: dict[str, Any]) -> bool:
    """Review once and persist atomically. False = duplicate delivery (safe to ack)."""
    normalized = validate_envelope(payload)
    event_id = str(normalized["eventId"])
    if await _already_processed(event_id):
        return False
    fields = await review_thread(normalized["aggregateId"], event_id)
    occurred_at = datetime.fromisoformat(str(normalized["occurredAt"]).replace("Z", "+00:00"))
    async with async_session_maker() as session:
        session.add(InboxEvent(
            event_id=event_id, event_type=str(normalized["eventType"]),
            schema_version=int(normalized["schemaVersion"]), aggregate_id=str(normalized["aggregateId"]),
            trace_id=normalized.get("traceId"), payload=normalized, occurred_at=occurred_at,
        ))
        session.add(QaReview(event_id=event_id, thread_id=str(normalized["aggregateId"]), **fields))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return False
    return True


def handle_message(body: Any, message: Any) -> None:
    """Acknowledge only after the review is safely committed."""
    try:
        payload = body if isinstance(body, dict) else json.loads(body if isinstance(body, str) else body.decode("utf-8"))
        asyncio.run(process_event(payload))
    except (ValueError, json.JSONDecodeError):
        LOGGER.warning("Rejecting invalid handoff event to dead-letter queue")
        message.reject(requeue=False)
        return
    except Exception:
        # Persistence/transport failure: the inbox uniqueness key makes replay safe.
        LOGGER.exception("QA event processing failed; requesting retry")
        message.reject(requeue=True)
        return
    message.ack()


def consume_forever() -> None:
    if not settings.RABBITMQ_URL:
        raise RuntimeError("RABBITMQ_URL is required for the QA worker")
    exchange = Exchange(QA_EXCHANGE, type="topic", durable=True)
    dead_letter_exchange = Exchange(QA_EXCHANGE + ".dlx", type="direct", durable=True)
    dead_letter_queue = Queue(QA_DLQ, exchange=dead_letter_exchange, routing_key="invalid", durable=True)
    queue = Queue(
        QA_QUEUE, exchange=exchange, routing_key="support.#", durable=True,
        queue_arguments={
            "x-dead-letter-exchange": dead_letter_exchange.name,
            "x-dead-letter-routing-key": "invalid",
        },
    )
    with Connection(settings.RABBITMQ_URL) as connection:
        dead_letter_queue.declare(channel=connection.default_channel)
        with Consumer(connection, queues=[queue], callbacks=[handle_message], accept=["json", "text/plain"]):
            while True:
                connection.drain_events(timeout=None)


if __name__ == "__main__":
    consume_forever()