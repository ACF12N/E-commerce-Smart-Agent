"""Sales lead persistence (P0-5): anonymous intent first, consent-gated contact.

Contact values are encrypted with the repository's existing Fernet field
encryption and only ever displayed masked. No marketing SMS/email/outbound
call is implemented or allowed here.
"""
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Field, SQLModel
from sqlalchemy import Column, DateTime, text


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SalesLead(SQLModel, table=True):
    """One lead per thread+member; contact fields stay empty without consent."""
    __tablename__ = "sales_lead"

    id: Optional[int] = Field(default=None, primary_key=True)
    thread_id: str = Field(index=True, max_length=128)
    member_id: int = Field(index=True)
    product_id: Optional[int] = Field(default=None)
    category: Optional[str] = Field(default=None, max_length=64)
    budget_min: Optional[str] = Field(default=None, max_length=24)
    budget_max: Optional[str] = Field(default=None, max_length=24)
    usage: Optional[str] = Field(default=None, max_length=64)
    need_summary: str = Field(default="", max_length=220)
    status: str = Field(default="new", max_length=16)  # new | following | closed (manual)
    contact_ciphertext: Optional[str] = Field(default=None)
    contact_masked: Optional[str] = Field(default=None, max_length=24)
    consent_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    created_at: datetime = Field(default_factory=_utcnow, sa_column=Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")))
    updated_at: datetime = Field(default_factory=_utcnow, sa_column=Column(DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")))