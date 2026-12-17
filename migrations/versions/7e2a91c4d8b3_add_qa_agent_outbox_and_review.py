"""Add QA agent outbox and quality review tables (third-project P0-4)

Revision ID: 7e2a91c4d8b3
Revises: c2b8e7d4a691
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "7e2a91c4d8b3"
down_revision: Union[str, None] = "c2b8e7d4a691"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "agent_outbox_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("aggregate_id", sa.String(length=128), nullable=False),
        sa.Column("trace_id", sa.String(length=128), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("publish_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.UniqueConstraint("event_id", name="uq_agent_outbox_event_event_id"),
    )
    op.create_index("ix_agent_outbox_event_event_type", "agent_outbox_event", ["event_type"])
    op.create_index("ix_agent_outbox_event_aggregate_id", "agent_outbox_event", ["aggregate_id"])
    op.create_index("ix_agent_outbox_event_published_at", "agent_outbox_event", ["published_at"])

    op.create_table(
        "qa_review",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column("thread_id", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'completed'")),
        sa.Column("summary", sa.String(), nullable=False, server_default=sa.text("''")),
        sa.Column("category", sa.String(length=32), nullable=False, server_default=sa.text("'其他'")),
        sa.Column("sentiment", sa.String(length=16), nullable=False, server_default=sa.text("'未知'")),
        sa.Column("risk_level", sa.String(length=8), nullable=False, server_default=sa.text("'中'")),
        sa.Column("sop_findings", sa.JSON(), nullable=True),
        sa.Column("llm_findings", sa.JSON(), nullable=True),
        sa.Column("suggested_actions", sa.JSON(), nullable=True),
        sa.Column("needs_human_review", sa.JSON(), nullable=True),
        sa.Column("policy_refs", sa.JSON(), nullable=True),
        sa.Column("message_range", sa.JSON(), nullable=True),
        sa.Column("reviewed_by", sa.Integer(), nullable=True),
        sa.Column("review_mark", sa.String(length=16), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.UniqueConstraint("event_id", name="uq_qa_review_event_id"),
    )
    op.create_index("ix_qa_review_thread_id", "qa_review", ["thread_id"])
    op.create_index("ix_qa_review_status", "qa_review", ["status"])


def downgrade() -> None:
    op.drop_index("ix_qa_review_status", table_name="qa_review")
    op.drop_index("ix_qa_review_thread_id", table_name="qa_review")
    op.drop_table("qa_review")
    op.drop_index("ix_agent_outbox_event_published_at", table_name="agent_outbox_event")
    op.drop_index("ix_agent_outbox_event_aggregate_id", table_name="agent_outbox_event")
    op.drop_index("ix_agent_outbox_event_event_type", table_name="agent_outbox_event")
    op.drop_table("agent_outbox_event")