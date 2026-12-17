"""QA agent persistence: Agent-side outbox and quality-review records (P0-4).

The outbox mirrors the Java commerce outbox pattern (durable row written in
the same transaction as the business transition, published asynchronously).
QaReview stores structured, PII-redacted review output; human operators mark
reviews as reviewed/misjudged. The QA agent never executes business actions.
"""
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import Column, DateTime, JSON, text
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AgentOutboxEvent(SQLModel, table=True):
    """Durable Agent-domain event awaiting RabbitMQ publication."""
    __tablename__ = "agent_outbox_event"

    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: str = Field(index=True, unique=True, max_length=36)
    event_type: str = Field(index=True, max_length=128)
    schema_version: int = Field(default=1)
    aggregate_id: str = Field(index=True, max_length=128)  # thread_id
    trace_id: Optional[str] = Field(default=None, max_length=128)
    payload: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    occurred_at: datetime = Field(sa_column=Column(DateTime, nullable=False))
    published_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    publish_attempts: int = Field(default=0)
    created_at: datetime = Field(default_factory=_utcnow, sa_column=Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")))


class QaReview(SQLModel, table=True):
    """One quality review per handoff-returned event (event_id is the idempotency key)."""
    __tablename__ = "qa_review"

    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: str = Field(index=True, unique=True, max_length=36)
    thread_id: str = Field(index=True, max_length=128)
    status: str = Field(default="completed", max_length=16)  # completed | failed
    summary: str = Field(default="")
    category: str = Field(default="其他", max_length=32)
    sentiment: str = Field(default="未知", max_length=16)
    risk_level: str = Field(default="中", max_length=8)
    sop_findings: list = Field(default_factory=list, sa_column=Column(JSON))
    llm_findings: dict = Field(default_factory=dict, sa_column=Column(JSON))
    suggested_actions: list = Field(default_factory=list, sa_column=Column(JSON))
    needs_human_review: list = Field(default_factory=list, sa_column=Column(JSON))
    policy_refs: list = Field(default_factory=list, sa_column=Column(JSON))
    message_range: dict = Field(default_factory=dict, sa_column=Column(JSON))
    reviewed_by: Optional[int] = Field(default=None)
    review_mark: Optional[str] = Field(default=None, max_length=16)  # reviewed | misjudged
    reviewed_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    error_code: Optional[str] = Field(default=None, max_length=128)  # exception class only, never raw text
    created_at: datetime = Field(default_factory=_utcnow, sa_column=Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")))
    updated_at: datetime = Field(default_factory=_utcnow, sa_column=Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")))