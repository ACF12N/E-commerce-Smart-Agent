"""Independent quality-review agent (P0-4).

This is NOT a node of the customer-support graph: it has its own state, its
own prompt, its own LangGraph entry, and runs in a separate worker process
triggered by ``support.handoff_returned`` events. It reviews a finished human
reception and produces a structured, traceable, PII-redacted result. It never
refunds, penalizes, or sends messages to customers; uncertain conclusions are
explicitly marked for human re-review.
"""
import logging
import re
from typing import Literal, Optional, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, SecretStr
from sqlmodel import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.graph.safety import redact_pii
from app.models.message import MessageCard

LOGGER = logging.getLogger(__name__)

COMPLAINT_PATTERN = re.compile(r"投诉|12315|12345|工信部|消协|消费者协会|律师函|起诉|曝光|媒体")
ABUSE_PATTERN = re.compile(r"骗子|欺诈|垃圾|辱骂|骂人")
_CITATION_POLICY = re.compile(r"policy_id=([^;\]]+);\s*version=([^;\]]+)")
MAX_TRANSCRIPT_MESSAGES = 60
MAX_TEXT_LENGTH = 500


class QaLlmReview(BaseModel):
    """Structured LLM output; every field is advisory, never an executed action."""
    summary: str
    category: Literal["售后退款", "物流发货", "商品咨询", "政策咨询", "投诉升级", "其他"]
    sentiment: Literal["平稳", "不满", "愤怒", "未知"]
    risk_level: Literal["低", "中", "高"]
    sop_issues: list[str]
    suggested_actions: list[str]
    needs_human_review: list[str]


class QaState(TypedDict):
    thread_id: str
    event_id: str
    messages: list[dict]          # redacted transcript {id, sender_type, text}
    policy_refs: list[dict]       # applicable policy versions cited in the thread
    sop_findings: list[dict]      # deterministic checks with message ids
    risk_flags: list[str]
    review: Optional[dict]        # QaLlmReview dump when the model succeeded
    status: str                   # completed | failed
    error_code: Optional[str]     # exception class name only, never raw text


qa_llm = ChatOpenAI(
    base_url=settings.OPENAI_BASE_URL,
    api_key=SecretStr(settings.OPENAI_API_KEY),
    model=settings.LLM_MODEL,
    temperature=0,
    timeout=settings.LLM_TIMEOUT_SECONDS,
)

QA_SYSTEM_PROMPT = (
    "你是电商客服质检员，复核一段已结束的人工接待。只依据提供的脱敏会话记录与确定性检查结果作答，"
    "不得编造会话中没有的事实。输出处置建议仅供人工参考，你不执行任何退款、处罚或给顾客发消息的操作。"
    "结论不确定时写入 needs_human_review；引用会话时给出消息编号。所有文本不得包含手机号、地址等个人信息。"
)


def deterministic_checks(messages: list[dict]) -> tuple[list[dict], list[str]]:
    """Rule-based SOP / risk signals; each finding references message ids."""
    findings: list[dict] = []
    flags: list[str] = []
    admin_messages = [m for m in messages if m["sender_type"] == "admin"]
    if not admin_messages:
        findings.append({"check": "admin_reply_present", "message_ids": [],
                         "detail": "人工接待期间没有坐席回复记录。"})
        flags.append("no_admin_reply")
    for message in admin_messages:
        if redact_pii(message["text"]) != message["text"]:
            findings.append({"check": "admin_reply_pii", "message_ids": [message["id"]],
                             "detail": "坐席回复疑似含明文个人信息，需人工核对。"})
            flags.append("pii_in_admin_reply")
    for message in messages:
        if message["sender_type"] != "user":
            continue
        if COMPLAINT_PATTERN.search(message["text"]):
            findings.append({"check": "complaint_escalation", "message_ids": [message["id"]],
                             "detail": "顾客表达投诉/升级意向。"})
            flags.append("complaint_escalation")
        if ABUSE_PATTERN.search(message["text"]):
            findings.append({"check": "abusive_language", "message_ids": [message["id"]],
                             "detail": "顾客使用激烈/辱骂措辞。"})
            flags.append("abusive_language")
    if messages and messages[-1]["sender_type"] == "user":
        findings.append({"check": "last_message_unanswered", "message_ids": [messages[-1]["id"]],
                         "detail": "会话最后一条是顾客消息，交还前未见后续回复。"})
    return findings, sorted(set(flags))


def extract_policy_refs(messages: list[dict]) -> list[dict]:
    """Applicable policy versions = citations actually emitted in the thread."""
    refs: list[dict] = []
    seen = set()
    for message in messages:
        if message["sender_type"] != "agent":
            continue
        for policy_id, version in _CITATION_POLICY.findall(message["text"]):
            key = (policy_id.strip(), version.strip())
            if key not in seen:
                seen.add(key)
                refs.append({"policy_id": key[0], "version": key[1], "message_id": message["id"]})
    return refs


async def collect_context(state: QaState) -> dict:
    """Load the thread transcript, redact PII, run deterministic checks."""
    async with async_session_maker() as session:
        rows = (await session.exec(
            select(MessageCard)
            .where(MessageCard.thread_id == state["thread_id"])
            .where(MessageCard.sender_type != "internal")  # encrypted internal notes stay private
            .order_by(MessageCard.created_at)  # type: ignore
            .limit(200)
        )).all()
    messages = []
    for row in rows[-MAX_TRANSCRIPT_MESSAGES:]:
        content = row.content or {}
        text = str(content.get("message") or content.get("event") or "")[:MAX_TEXT_LENGTH]
        if not text:
            continue
        messages.append({"id": row.id, "sender_type": row.sender_type, "text": redact_pii(text)})
    findings, flags = deterministic_checks(messages)
    return {
        "messages": messages,
        "policy_refs": extract_policy_refs(messages),
        "sop_findings": findings,
        "risk_flags": flags,
    }


async def llm_review(state: QaState) -> dict:
    """Structured model review; failure degrades to a human-review record."""
    if not state["messages"]:
        return {"status": "failed", "error_code": "EmptyTranscript", "review": None}
    transcript = "\n".join(
        f"[{m['id']}] {m['sender_type']}: {m['text']}" for m in state["messages"]
    )
    checks = "\n".join(f"- {f['check']}: {f['detail']} (消息 {f['message_ids']})"
                       for f in state["sop_findings"]) or "（无）"
    policies = "\n".join(f"- {p['policy_id']} {p['version']} (消息 {p['message_id']})"
                         for p in state["policy_refs"]) or "（无）"
    try:
        classifier = qa_llm.with_structured_output(QaLlmReview)
        decision = await classifier.ainvoke([
            SystemMessage(content=QA_SYSTEM_PROMPT),
            HumanMessage(content=(
                f"会话记录（已脱敏）：\n{transcript}\n\n"
                f"确定性检查结果：\n{checks}\n\n"
                f"会话中引用过的政策版本：\n{policies}\n\n"
                "请输出工单摘要、问题分类、SOP 合规问题、客户情绪、风险等级、建议后续动作与需人工核对项。"
            )),
        ])
        review = QaLlmReview.model_validate(decision)
        # Defense in depth: redact model output before it is persisted.
        review.summary = redact_pii(review.summary)[:1000]
        review.sop_issues = [redact_pii(item)[:300] for item in review.sop_issues]
        review.suggested_actions = [redact_pii(item)[:300] for item in review.suggested_actions]
        review.needs_human_review = [redact_pii(item)[:300] for item in review.needs_human_review]
        return {"status": "completed", "review": review.model_dump(), "error_code": None}
    except Exception as exc:
        # QA failure must never break the complaint main flow: record a failed
        # review flagged for humans; only the exception class name is kept.
        LOGGER.warning("QA model review failed (%s)", type(exc).__name__)
        return {"status": "failed", "error_code": type(exc).__name__, "review": None}


qa_workflow = StateGraph(QaState)
qa_workflow.add_node("collect_context", collect_context)
qa_workflow.add_node("llm_review", llm_review)
qa_workflow.add_edge(START, "collect_context")
qa_workflow.add_edge("collect_context", "llm_review")
qa_workflow.add_edge("llm_review", END)
qa_graph = qa_workflow.compile()


async def review_thread(thread_id: str, event_id: str) -> dict:
    """Run the QA graph and return QaReview field values (persistence is the worker's job)."""
    initial: QaState = {
        "thread_id": thread_id, "event_id": event_id, "messages": [], "policy_refs": [],
        "sop_findings": [], "risk_flags": [], "review": None, "status": "completed", "error_code": None,
    }
    result = await qa_graph.ainvoke(initial)
    review = result.get("review") or {}
    needs_human = list(review.get("needs_human_review") or [])
    if result["status"] != "completed":
        needs_human.append("质检模型调用失败，本单需人工复核。")
    if result["risk_flags"]:
        needs_human.append("确定性风险信号：" + "、".join(result["risk_flags"]) + "，需人工确认。")
    return {
        "status": result["status"],
        "summary": review.get("summary", ""),
        "category": review.get("category", "其他"),
        "sentiment": review.get("sentiment", "未知"),
        "risk_level": review.get("risk_level", "中"),
        "sop_findings": result["sop_findings"],
        "llm_findings": {"sop_issues": review.get("sop_issues", [])},
        "suggested_actions": review.get("suggested_actions", []),
        "needs_human_review": needs_human,
        "policy_refs": result["policy_refs"],
        "message_range": {
            "first": result["messages"][0]["id"] if result["messages"] else None,
            "last": result["messages"][-1]["id"] if result["messages"] else None,
            "count": len(result["messages"]),
        },
        "error_code": result.get("error_code"),
    }