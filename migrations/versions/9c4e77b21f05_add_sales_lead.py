"""Add sales lead table (third-project P0-5)

Revision ID: 9c4e77b21f05
Revises: 7e2a91c4d8b3
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "9c4e77b21f05"
down_revision: Union[str, None] = "7e2a91c4d8b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sales_lead",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("thread_id", sa.String(length=128), nullable=False),
        sa.Column("member_id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=True),
        sa.Column("category", sa.String(length=64), nullable=True),
        sa.Column("budget_min", sa.String(length=24), nullable=True),
        sa.Column("budget_max", sa.String(length=24), nullable=True),
        sa.Column("usage", sa.String(length=64), nullable=True),
        sa.Column("need_summary", sa.String(length=220), nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'new'")),
        sa.Column("contact_ciphertext", sa.String(), nullable=True),
        sa.Column("contact_masked", sa.String(length=24), nullable=True),
        sa.Column("consent_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
    )
    op.create_index("ix_sales_lead_thread_id", "sales_lead", ["thread_id"])
    op.create_index("ix_sales_lead_member_id", "sales_lead", ["member_id"])


def downgrade() -> None:
    op.drop_index("ix_sales_lead_member_id", table_name="sales_lead")
    op.drop_index("ix_sales_lead_thread_id", table_name="sales_lead")
    op.drop_table("sales_lead")