"""P0-5 lead capture: anonymous intent, consent-gated encrypted contact, isolation."""
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.field_encryption import decrypt_internal_note
from app.models.lead import SalesLead
from app.services import leads

ROOT = Path(__file__).resolve().parents[1]
PHONE = "13812345678"


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.added = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def exec(self, _stmt):
        return _FakeResult(self.rows)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    async def refresh(self, _obj):
        pass


# ---------- pure helpers ----------

def test_intent_usage_budget_extraction():
    assert leads.has_purchase_intent("想买个耳机")
    assert leads.has_purchase_intent("推荐几双跑鞋")
    assert not leads.has_purchase_intent("我的订单到哪了")
    assert leads.extract_usage("推荐几双跑鞋") == "跑鞋"
    assert leads.extract_usage("办公用的笔记本") == "办公"
    assert leads.extract_budget("预算2000-3000") == ("2000", "3000")
    assert leads.extract_budget("3000元以内") == ("3000", "3000")
    assert leads.extract_budget("预算：1500") == ("1500", "1500")
    assert leads.extract_budget("随便看看") == (None, None)


def test_mask_and_consent_helpers():
    assert leads.mask_contact(PHONE) == "138****5678"
    assert leads.extract_phone(f"我的电话是{PHONE}") == PHONE
    assert leads.extract_phone("订单号12345678901") is None
    assert leads.consent_given("同意联系，电话13812345678")
    assert leads.consent_given("可以联系我")
    assert not leads.consent_given(f"我的电话是{PHONE}")


def test_clarification_asks_only_missing_and_never_contact():
    question = leads.clarification_question("想买个耳机")
    assert "使用场景" in question and "预算" in question
    assert "手机" not in question and "电话" not in question and "联系方式" not in question
    assert leads.clarification_question("推荐几双跑鞋") is None  # usage known
    assert leads.clarification_question("想买个办公笔记本") is None  # usage known, budget collected later
    assert leads.clarification_question("想买个办公笔记本预算5000") is None
    assert leads.clarification_question("订单到哪了") is None


# ---------- record_lead ----------

@pytest.mark.asyncio
async def test_anonymous_lead_created_without_contact(monkeypatch):
    session = _FakeSession()
    monkeypatch.setattr(leads, "async_session_maker", lambda: session)
    lead = await leads.record_lead(thread_id="1_t1", member_id=1, question="想买个耳机，预算2000")
    assert lead is not None and session.committed
    assert lead.budget_min == "2000" and lead.category is None
    assert lead.contact_ciphertext is None and lead.contact_masked is None and lead.consent_at is None
    assert lead.status == "new"


@pytest.mark.asyncio
async def test_phone_without_consent_is_never_stored(monkeypatch):
    existing = SalesLead(thread_id="1_t1", member_id=1, need_summary="想买耳机")
    session = _FakeSession(rows=[existing])
    monkeypatch.setattr(leads, "async_session_maker", lambda: session)
    lead = await leads.record_lead(thread_id="1_t1", member_id=1, question=f"我的电话是{PHONE}")
    assert lead is existing
    assert lead.contact_ciphertext is None and lead.contact_masked is None and lead.consent_at is None


@pytest.mark.asyncio
async def test_explicit_consent_encrypts_and_masks(monkeypatch):
    existing = SalesLead(thread_id="1_t1", member_id=1)
    session = _FakeSession(rows=[existing])
    monkeypatch.setattr(leads, "async_session_maker", lambda: session)
    lead = await leads.record_lead(thread_id="1_t1", member_id=1, question=f"同意联系，我的电话{PHONE}")
    assert lead.contact_ciphertext and lead.contact_ciphertext != PHONE
    assert decrypt_internal_note(lead.contact_ciphertext) == PHONE
    assert lead.contact_masked == "138****5678"
    assert lead.consent_at is not None


@pytest.mark.asyncio
async def test_need_summary_is_redacted(monkeypatch):
    session = _FakeSession()
    monkeypatch.setattr(leads, "async_session_maker", lambda: session)
    lead = await leads.record_lead(thread_id="1_t1", member_id=1, question=f"想买耳机，电话{PHONE}")
    assert PHONE not in lead.need_summary
    assert "[PHONE_REDACTED]" in lead.need_summary


@pytest.mark.asyncio
async def test_no_intent_no_phone_creates_nothing(monkeypatch):
    session = _FakeSession()
    monkeypatch.setattr(leads, "async_session_maker", lambda: session)
    assert await leads.record_lead(thread_id="1_t1", member_id=1, question="订单到哪了") is None
    assert session.added == [] and not session.committed


# ---------- fail-soft + PII hygiene ----------

@pytest.mark.asyncio
async def test_capture_failure_never_breaks_guide_and_logs_no_pii(monkeypatch, caplog):
    async def broken(**_kwargs):
        raise RuntimeError(f"db error mentioning {PHONE}")

    monkeypatch.setattr(leads, "record_lead", broken)
    with caplog.at_level(logging.WARNING):
        extras = await leads.capture_lead_safe(
            {"question": f"想买耳机，电话{PHONE}", "thread_id": "1_t1", "user_id": 1},
            {"products": []},
        )
    assert PHONE not in caplog.text
    # No consent -> privacy notice; the guide answer itself is unaffected.
    assert "未保存您的联系方式" in extras.get("lead_followup", "")


@pytest.mark.asyncio
async def test_guide_node_asks_clarification_for_vague_intent(monkeypatch):
    from app.graph import nodes

    class FakeCommerce:
        def __init__(self, *a, **k):
            pass

        async def search_products(self, query):
            return [{"id": 3, "name": "耳机X", "price": 299.0, "stock": 8, "categoryName": "耳机"}]

    monkeypatch.setattr(nodes, "CommerceClient", FakeCommerce)
    monkeypatch.setattr(leads, "record_lead", AsyncMock(return_value=None))
    result = await nodes.guide({"question": "想买个耳机", "user_id": 1, "thread_id": "1_t1"})
    assert "使用场景" in result["lead_followup"] and "预算" in result["lead_followup"]


@pytest.mark.asyncio
async def test_guide_node_keeps_upstream_answer_when_usage_known(monkeypatch):
    from app.graph import nodes

    class FakeCommerce:
        def __init__(self, *a, **k):
            pass

        async def search_products(self, query):
            return [{"id": 3, "name": "Running Shoe", "price": 299.0, "stock": 8}]

    monkeypatch.setattr(nodes, "CommerceClient", FakeCommerce)
    monkeypatch.setattr(leads, "record_lead", AsyncMock(return_value=None))
    result = await nodes.guide({"question": "推荐几双跑鞋", "user_id": 1, "thread_id": "1_t2"})
    assert "lead_followup" not in result  # upstream exact-answer test stays valid


@pytest.mark.asyncio
async def test_generate_appends_lead_followup(monkeypatch):
    from app.graph import nodes

    class FakeLLM:
        async def ainvoke(self, _messages):
            return SimpleNamespace(content="为您找到以下商品。")

    monkeypatch.setattr(nodes, "llm", FakeLLM())
    result = await nodes.generate({
        "question": "想买个耳机",
        "products": [{"name": "耳机X", "price": 299.0, "stock": 8}],
        "lead_followup": "为了推荐更准，想先确认：主要使用场景、预算范围？",
    })
    assert result["answer"].endswith("为了推荐更准，想先确认：主要使用场景、预算范围？")


# ---------- admin visibility + isolation ----------

@pytest.mark.asyncio
async def test_admin_lead_list_masks_contact_and_hides_ciphertext(monkeypatch):
    from app.api.v1 import admin
    row = SalesLead(id=1, thread_id="1_t1", member_id=1, need_summary="想买耳机",
                    contact_ciphertext="enc", contact_masked="138****5678")
    monkeypatch.setattr(admin, "async_session_maker", lambda: _FakeSession(rows=[row]))
    payload = (await admin.list_sales_leads(admin_id=7))[0]
    assert payload["contact_masked"] == "138****5678" and payload["has_contact"] is True
    assert "contact_ciphertext" not in payload and "member_id" not in payload


def test_lead_endpoint_is_admin_only_and_no_customer_route_exists():
    admin_source = (ROOT / "app/api/v1/admin.py").read_text(encoding="utf-8")
    signature = admin_source.split("async def list_sales_leads")[1].split("):")[0]
    assert "Depends(get_admin_user_id)" in signature
    chat_source = (ROOT / "app/api/v1/chat.py").read_text(encoding="utf-8")
    assert "/leads" not in chat_source  # customers never read leads
    lead_service = (ROOT / "app/services/leads.py").read_text(encoding="utf-8")
    assert "member_id == member_id" in lead_service  # thread+member scoped lookup
    assert "httpx" not in lead_service  # no outbound marketing capability


def test_desk_has_read_only_lead_panel():
    desk = (ROOT / "apps/agent-desk-ts/src/app/page.tsx").read_text(encoding="utf-8")
    assert "LeadsPanel" in desk and "/api/leads" in desk
    route = (ROOT / "apps/agent-desk-ts/src/app/api/leads/route.ts").read_text(encoding="utf-8")
    assert "adminToken" in route