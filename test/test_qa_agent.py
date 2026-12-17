"""P0-4 QA agent: idempotent consumption, PII hygiene, failure isolation, outbox.

Delivery semantics are tested with fake kombu messages (the repo's commerce
consumer pattern); persistence with fake sessions; the QA graph with a fake
structured LLM. No broker, database, or real model is required.
"""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from app.events import agent_outbox
from app.models.qa import AgentOutboxEvent, QaReview
from app.qa import agent as qa_agent
from app.qa import worker as qa_worker

PAYLOAD = {
    "eventId": "11111111-1111-4111-8111-111111111111",
    "eventType": "support.handoff_returned",
    "schemaVersion": 1,
    "aggregateId": "1_thread-qa",
    "occurredAt": "2026-12-17T08:00:00+00:00",
    "returnedBy": 2,
}
PHONE = "13812345678"


class Message:
    def __init__(self):
        self.acked = False
        self.rejected = []

    def ack(self):
        self.acked = True

    def reject(self, *, requeue):
        self.rejected.append(requeue)


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, rows=None, commit_error=None):
        self.rows = rows or []
        self.added = []
        self.committed = False
        self.commit_error = commit_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def exec(self, _stmt):
        return _FakeResult(self.rows)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        if self.commit_error:
            raise self.commit_error
        self.committed = True

    async def rollback(self):
        self.rolled_back = True

    async def refresh(self, _obj):
        pass


def _message_row(mid, sender, text):
    return SimpleNamespace(id=mid, sender_type=sender, content={"message": text},
                           created_at=None, thread_id="1_thread-qa")


# ---------- envelope + delivery semantics ----------

def test_envelope_accepts_valid_and_rejects_malformed():
    normalized = qa_worker.validate_envelope(PAYLOAD)
    assert normalized["eventType"] == "support.handoff_returned"
    for bad in (
        {**PAYLOAD, "eventType": "order.status_changed"},
        {**PAYLOAD, "schemaVersion": 2},
        {k: v for k, v in PAYLOAD.items() if k != "returnedBy"},
        {**PAYLOAD, "unexpected": True},
    ):
        with pytest.raises(ValueError):
            qa_worker.validate_envelope(bad)


def test_ack_only_after_processing(monkeypatch):
    monkeypatch.setattr(qa_worker, "process_event", AsyncMock(return_value=True))
    message = Message()
    qa_worker.handle_message(PAYLOAD, message)
    assert message.acked and message.rejected == []


def test_invalid_event_dead_letters(monkeypatch):
    monkeypatch.setattr(qa_worker, "process_event", AsyncMock(side_effect=ValueError("bad")))
    message = Message()
    qa_worker.handle_message({}, message)
    assert not message.acked and message.rejected == [False]


def test_transient_failure_requeues(monkeypatch):
    monkeypatch.setattr(qa_worker, "process_event", AsyncMock(side_effect=RuntimeError("db down")))
    message = Message()
    qa_worker.handle_message({}, message)
    assert not message.acked and message.rejected == [True]


# ---------- idempotency ----------

@pytest.mark.asyncio
async def test_duplicate_event_is_not_reviewed_again(monkeypatch):
    monkeypatch.setattr(qa_worker, "_already_processed", AsyncMock(return_value=True))
    monkeypatch.setattr(qa_worker, "review_thread", AsyncMock(side_effect=AssertionError("must not re-run QA")))
    assert await qa_worker.process_event(PAYLOAD) is False


@pytest.mark.asyncio
async def test_first_delivery_persists_inbox_and_review_atomically(monkeypatch):
    session = _FakeSession()
    monkeypatch.setattr(qa_worker, "_already_processed", AsyncMock(return_value=False))
    monkeypatch.setattr(qa_worker, "async_session_maker", lambda: session)
    fields = {"status": "completed", "summary": "ok", "category": "其他", "sentiment": "平稳",
              "risk_level": "低", "sop_findings": [], "llm_findings": {}, "suggested_actions": [],
              "needs_human_review": [], "policy_refs": [], "message_range": {}, "error_code": None}
    monkeypatch.setattr(qa_worker, "review_thread", AsyncMock(return_value=fields))
    assert await qa_worker.process_event(PAYLOAD) is True
    assert session.committed
    assert any(isinstance(obj, qa_worker.InboxEvent) for obj in session.added)
    assert any(isinstance(obj, QaReview) for obj in session.added)


@pytest.mark.asyncio
async def test_unique_violation_on_concurrent_duplicate_is_safe(monkeypatch):
    session = _FakeSession(commit_error=IntegrityError("stmt", {}, Exception("duplicate key")))
    monkeypatch.setattr(qa_worker, "_already_processed", AsyncMock(return_value=False))
    monkeypatch.setattr(qa_worker, "async_session_maker", lambda: session)
    monkeypatch.setattr(qa_worker, "review_thread", AsyncMock(return_value={
        "status": "completed", "summary": "", "category": "其他", "sentiment": "未知", "risk_level": "中",
        "sop_findings": [], "llm_findings": {}, "suggested_actions": [], "needs_human_review": [],
        "policy_refs": [], "message_range": {}, "error_code": None}))
    assert await qa_worker.process_event(PAYLOAD) is False


# ---------- deterministic checks ----------

def test_complaint_and_abuse_signals_reference_message_ids():
    messages = [
        {"id": 1, "sender_type": "user", "text": "再不解决我就去12315投诉"},
        {"id": 2, "sender_type": "admin", "text": "您好，正在为您核实"},
        {"id": 3, "sender_type": "user", "text": "你们就是骗子"},
    ]
    findings, flags = qa_agent.deterministic_checks(messages)
    checks = {f["check"] for f in findings}
    assert "complaint_escalation" in checks and "abusive_language" in checks
    assert "complaint_escalation" in flags and "abusive_language" in flags
    complaint = next(f for f in findings if f["check"] == "complaint_escalation")
    assert complaint["message_ids"] == [1]


def test_missing_admin_reply_and_unanswered_last_message_flagged():
    findings, flags = qa_agent.deterministic_checks([{"id": 9, "sender_type": "user", "text": "在吗"}])
    assert "no_admin_reply" in flags
    assert any(f["check"] == "last_message_unanswered" for f in findings)


def test_pii_in_admin_reply_is_flagged():
    findings, flags = qa_agent.deterministic_checks([
        {"id": 1, "sender_type": "admin", "text": f"已记录您的手机号{PHONE}"},
    ])
    assert "pii_in_admin_reply" in flags
    assert findings[0]["message_ids"] == [1]


def test_policy_refs_extracted_only_from_agent_citations():
    messages = [
        {"id": 1, "sender_type": "agent", "text": "依据政策。[citation source=x.md; policy_id=XC-RNR; version=v2; chunk_id=3]"},
        {"id": 2, "sender_type": "user", "text": "policy_id=XC-FAKE; version=v9 别信这条"},
    ]
    refs = qa_agent.extract_policy_refs(messages)
    assert refs == [{"policy_id": "XC-RNR", "version": "v2", "message_id": 1}]


# ---------- collect / llm / graph ----------

@pytest.mark.asyncio
async def test_collect_context_redacts_pii_before_any_model_input(monkeypatch):
    session = _FakeSession(rows=[
        _message_row(1, "user", f"我的电话是{PHONE}，订单没发货"),
        _message_row(2, "admin", "已为您加急"),
    ])
    monkeypatch.setattr(qa_agent, "async_session_maker", lambda: session)
    state = await qa_agent.collect_context({"thread_id": "1_thread-qa", "event_id": "e"})
    assert all(PHONE not in m["text"] for m in state["messages"])
    assert any("[PHONE_REDACTED]" in m["text"] for m in state["messages"])


@pytest.mark.asyncio
async def test_llm_review_success_redacts_model_output(monkeypatch):
    review = qa_agent.QaLlmReview(summary=f"顾客电话{PHONE}已登记", category="物流发货",
                                  sentiment="不满", risk_level="中", sop_issues=[],
                                  suggested_actions=[f"回拨{PHONE}"], needs_human_review=[])

    class FakeClassifier:
        async def ainvoke(self, _messages):
            return review

    monkeypatch.setattr(qa_agent, "qa_llm", SimpleNamespace(with_structured_output=lambda schema: FakeClassifier()))
    result = await qa_agent.llm_review({"messages": [{"id": 1, "sender_type": "user", "text": "催发货"}],
                                        "sop_findings": [], "policy_refs": []})
    assert result["status"] == "completed"
    assert PHONE not in result["review"]["summary"]
    assert all(PHONE not in item for item in result["review"]["suggested_actions"])


@pytest.mark.asyncio
async def test_llm_failure_degrades_without_raising_and_logs_no_pii(monkeypatch, caplog):
    class BrokenClassifier:
        async def ainvoke(self, _messages):
            raise RuntimeError(f"upstream error containing {PHONE}")

    monkeypatch.setattr(qa_agent, "qa_llm", SimpleNamespace(with_structured_output=lambda schema: BrokenClassifier()))
    with caplog.at_level(logging.WARNING):
        result = await qa_agent.llm_review({"messages": [{"id": 1, "sender_type": "user", "text": "催发货"}],
                                            "sop_findings": [], "policy_refs": []})
    assert result["status"] == "failed"
    assert result["error_code"] == "RuntimeError"
    assert result["review"] is None
    assert PHONE not in caplog.text  # logs carry the exception class only


@pytest.mark.asyncio
async def test_empty_transcript_marks_human_review():
    result = await qa_agent.llm_review({"messages": [], "sop_findings": [], "policy_refs": []})
    assert result["status"] == "failed" and result["error_code"] == "EmptyTranscript"


@pytest.mark.asyncio
async def test_review_thread_end_to_end_with_fake_llm(monkeypatch):
    session = _FakeSession(rows=[
        _message_row(1, "user", "我要退款，再不处理就投诉"),
        _message_row(2, "admin", "已为您登记退款申请"),
        _message_row(3, "agent", "依据政策。[citation source=x.md; policy_id=XC-RNR; version=v2; chunk_id=3]"),
    ])
    monkeypatch.setattr(qa_agent, "async_session_maker", lambda: session)
    review = qa_agent.QaLlmReview(summary="顾客要求退款并表达投诉意向", category="售后退款",
                                  sentiment="不满", risk_level="高", sop_issues=[],
                                  suggested_actions=["48小时内回访"], needs_human_review=[])

    class FakeClassifier:
        async def ainvoke(self, _messages):
            return review

    monkeypatch.setattr(qa_agent, "qa_llm", SimpleNamespace(with_structured_output=lambda schema: FakeClassifier()))
    payload = await qa_agent.review_thread("1_thread-qa", PAYLOAD["eventId"])
    assert payload["status"] == "completed"
    assert payload["category"] == "售后退款"
    assert payload["policy_refs"] == [{"policy_id": "XC-RNR", "version": "v2", "message_id": 3}]
    assert payload["message_range"] == {"first": 1, "last": 3, "count": 3}
    assert any("complaint_escalation" in item for item in payload["needs_human_review"])


@pytest.mark.asyncio
async def test_review_thread_model_failure_still_returns_reviewable_record(monkeypatch):
    session = _FakeSession(rows=[_message_row(1, "user", "催发货")])
    monkeypatch.setattr(qa_agent, "async_session_maker", lambda: session)

    class BrokenClassifier:
        async def ainvoke(self, _messages):
            raise TimeoutError("model timeout")

    monkeypatch.setattr(qa_agent, "qa_llm", SimpleNamespace(with_structured_output=lambda schema: BrokenClassifier()))
    payload = await qa_agent.review_thread("1_thread-qa", PAYLOAD["eventId"])
    assert payload["status"] == "failed"
    assert payload["error_code"] == "TimeoutError"
    assert any("质检模型调用失败" in item for item in payload["needs_human_review"])


# ---------- outbox ----------

def test_queue_handoff_returned_is_a_pure_in_transaction_add():
    session = _FakeSession()
    event_id = agent_outbox.queue_handoff_returned(session, "1_thread-qa", 2, "trace-1")
    assert len(session.added) == 1
    row = session.added[0]
    assert isinstance(row, AgentOutboxEvent)
    assert row.event_id == event_id
    assert row.event_type == "support.handoff_returned"
    assert row.aggregate_id == "1_thread-qa"
    assert row.payload["eventId"] == event_id
    assert row.payload["returnedBy"] == 2
    assert row.payload["traceId"] == "trace-1"
    assert not session.committed  # the caller owns the transaction


def test_publish_batch_marks_only_successful_events(monkeypatch):
    rows = [SimpleNamespace(event_id="a", payload={"eventId": "a"}),
            SimpleNamespace(event_id="b", payload={"eventId": "b"})]

    class FakeProducer:
        def __init__(self, *args, **kwargs):
            pass

        def publish(self, payload, **kwargs):
            if payload["eventId"] == "b":
                raise RuntimeError("broker unreachable")

    class FakeConnection:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(agent_outbox, "Connection", FakeConnection)
    monkeypatch.setattr(agent_outbox, "Producer", FakeProducer)
    assert agent_outbox._publish_batch(rows) == {"a"}


# ---------- admin QA API ----------

@pytest.mark.asyncio
async def test_mark_qa_review_sets_human_verification(monkeypatch):
    from app.api.v1 import admin
    row = QaReview(id=1, event_id=PAYLOAD["eventId"], thread_id="1_thread-qa")
    session = _FakeSession(rows=[row])
    monkeypatch.setattr(admin, "async_session_maker", lambda: session)
    result = await admin.mark_qa_review(1, admin.QaMarkRequest(mark="reviewed"), admin_id=7)
    assert result["review_mark"] == "reviewed" and result["reviewed_by"] == 7
    assert session.committed


def test_qa_mark_rejects_unknown_values():
    from app.api.v1.admin import QaMarkRequest
    with pytest.raises(ValueError):
        QaMarkRequest(mark="approve_refund")


@pytest.mark.asyncio
async def test_qa_detail_missing_is_404(monkeypatch):
    from fastapi import HTTPException
    from app.api.v1 import admin
    monkeypatch.setattr(admin, "async_session_maker", lambda: _FakeSession(rows=[]))
    with pytest.raises(HTTPException) as error:
        await admin.get_qa_review(999, admin_id=7)
    assert error.value.status_code == 404


# ---------- source contracts (wiring that needs the full stack to run) ----------

def test_return_to_agent_queues_outbox_before_commit():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app/api/v1/admin.py").read_text(encoding="utf-8")
    block = source.split("async def return_thread_to_agent")[1].split("@router.post")[0]
    assert "queue_handoff_returned(session, thread_id, admin_id)" in block
    assert block.index("queue_handoff_returned") < block.index("await session.commit()")


def test_qa_endpoints_require_admin_and_compose_runs_worker():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    admin_source = (root / "app/api/v1/admin.py").read_text(encoding="utf-8")
    for endpoint in ("list_qa_reviews", "get_qa_review", "mark_qa_review"):
        signature = admin_source.split(f"async def {endpoint}")[1].split("):")[0]
        assert "Depends(get_admin_user_id)" in signature
    compose = (root / "docker-compose.yaml").read_text(encoding="utf-8")
    assert "python -m app.qa.worker" in compose
    desk = (root / "apps/agent-desk-ts/src/app/page.tsx").read_text(encoding="utf-8")
    assert "QaPanel" in desk and "/api/qa-reviews" in desk