"""Minimal guided-selling lead capture (P0-5).

Rules:
- Purchase intent creates/updates an ANONYMOUS lead (thread, member, category,
  budget, usage, redacted need summary). Contact is never requested.
- A phone number is stored ONLY when the same user message also carries an
  explicit consent phrase; storage uses the existing Fernet field encryption
  and the display value is masked. Without consent nothing is persisted.
- No marketing messages, no outbound calls: this module has no send capability.
- Persistence failures degrade silently (warning with exception class only);
  lead capture must never break the shopping-advice main flow.
"""
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import select

from app.core.database import async_session_maker
from app.core.field_encryption import encrypt_internal_note
from app.graph.safety import redact_pii
from app.models.lead import SalesLead

LOGGER = logging.getLogger(__name__)

PURCHASE_INTENT_PATTERN = re.compile(r"想买|想入|推荐|预算|有没有|求推荐|种草|入手|打算买")
USAGE_PATTERN = re.compile(r"跑步|跑鞋|运动|健身|办公|游戏|电竞|拍照|摄影|学习|网课|通勤|降噪|送人|送礼|家用|出差|续航|商务")
BUDGET_PATTERN = re.compile(r"预算\s*[:：]?\s*(\d{2,7})(?:\s*[-~到至]\s*(\d{2,7}))?|(\d{2,7})\s*(?:元|块)?\s*(?:以内|以下|左右)")
PHONE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
CONSENT_PATTERN = re.compile(r"同意联系|同意.{0,6}联系|愿意.{0,6}联系|可以联系我|方便联系|请致电|给我打电话|联系我吧")
USAGE_LABELS = ("跑步", "运动", "健身", "办公", "游戏", "电竞", "拍照", "学习", "网课", "通勤", "降噪", "送人", "送礼", "家用", "出差", "续航", "商务")


def has_purchase_intent(question: str) -> bool:
    return bool(PURCHASE_INTENT_PATTERN.search(question))


def extract_usage(question: str) -> Optional[str]:
    match = USAGE_PATTERN.search(question)
    return match.group(0) if match else None


def extract_budget(question: str) -> tuple[Optional[str], Optional[str]]:
    match = BUDGET_PATTERN.search(question)
    if not match:
        return None, None
    if match.group(1):
        low = match.group(1)
        return low, match.group(2) or low
    return match.group(3), match.group(3)


def extract_phone(question: str) -> Optional[str]:
    match = PHONE_PATTERN.search(question)
    return match.group(0) if match else None


def consent_given(question: str) -> bool:
    return bool(CONSENT_PATTERN.search(question))


def mask_contact(phone: str) -> str:
    return phone[:3] + "****" + phone[-4:] if len(phone) >= 7 else "****"


def clarification_question(question: str) -> Optional[str]:
    """Clarify only when BOTH key dimensions (usage, budget) are missing.

    A request that already names a usage or a budget is specific enough to
    answer directly; the lead is still recorded and the missing dimension can
    be collected in later turns. Never asks for contact information.
    """
    if not has_purchase_intent(question):
        return None
    if extract_usage(question) or extract_budget(question) != (None, None):
        return None
    return "为了推荐更准，想先确认：主要使用场景（如通勤、运动、办公、游戏）、预算范围？"


async def record_lead(*, thread_id: str, member_id: int, question: str,
                      product_id: Optional[int] = None,
                      category: Optional[str] = None) -> Optional[SalesLead]:
    """Create/update the thread's lead. Contact only with explicit consent."""
    intent = has_purchase_intent(question)
    phone = extract_phone(question)
    if not intent and not phone:
        return None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        lead = (await session.exec(
            select(SalesLead)
            .where(SalesLead.thread_id == thread_id)
            .where(SalesLead.member_id == member_id)
            .order_by(SalesLead.id.desc())  # type: ignore
            .limit(1)
        )).first()
        if intent:
            if lead is None:
                lead = SalesLead(thread_id=thread_id, member_id=member_id)
                session.add(lead)
            budget_min, budget_max = extract_budget(question)
            usage = extract_usage(question)
            if budget_min:
                lead.budget_min, lead.budget_max = budget_min, budget_max
            if usage:
                lead.usage = usage
            if product_id:
                lead.product_id = product_id
            if category:
                lead.category = category[:64]
            lead.need_summary = redact_pii(question)[:220]
            lead.updated_at = now
        if lead is not None and phone and consent_given(question):
            # Explicit consent in the user's own message; encrypt, mask, stamp.
            lead.contact_ciphertext = encrypt_internal_note(phone)
            lead.contact_masked = mask_contact(phone)
            lead.consent_at = now
            lead.updated_at = now
        await session.commit()
        if lead is not None:
            await session.refresh(lead)
        return lead


async def capture_lead_safe(state: dict, result: dict) -> dict:
    """Fail-soft wrapper used by the guide node; returns extra state fields."""
    question = state.get("question", "")
    extras: dict = {}
    try:
        product_id = None
        category = None
        detail = result.get("product_detail") or {}
        product = detail.get("product") or {}
        if product.get("id"):
            product_id = product["id"]
            category = product.get("categoryName")
        products = result.get("products") or []
        if products and not category:
            category = products[0].get("categoryName")
        await record_lead(
            thread_id=state.get("thread_id", ""), member_id=int(state.get("user_id", 0)),
            question=question, product_id=product_id, category=category,
        )
    except Exception as exc:
        # Never log the question or contact value; class name only.
        LOGGER.warning("Lead capture failed (%s)", type(exc).__name__)
    followup = clarification_question(question)
    phone = extract_phone(question)
    if phone and not consent_given(question):
        notice = "为保护隐私，未保存您的联系方式。如愿意接受人工跟进，请明确回复“同意联系”。"
        followup = f"{followup}\n{notice}" if followup else notice
    if followup:
        extras["lead_followup"] = followup
    return extras