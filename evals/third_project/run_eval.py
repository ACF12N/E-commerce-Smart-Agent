"""Reproducible third-project evaluation runner (P0-6).

Modes:
- offline (default): evaluates the deterministic layers against authored
  expectations. No LLM, database, or broker required. Live-mode cases are
  reported as skipped, never silently passed.
- live: drives the compiled support graph with the configured real LLM and
  fixture commerce data (intent routing, multi-turn, injection refusal,
  citation-preserving generation). Requires OPENAI_BASE_URL/OPENAI_API_KEY.
  Retrieval quality against the real vector store needs the Docker stack and
  is reported separately as stack-pending.

Every result row carries measured engine-level latency; token/cost accounting
is only available from the LLM provider side and is not fabricated here.
"""
import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
for key, value in {
    "PROJECT_NAME": "eval-agent", "API_V1_STR": "/api/v1",
    "POSTGRES_SERVER": "localhost", "POSTGRES_USER": "postgres", "POSTGRES_PASSWORD": "eval",
    "POSTGRES_DB": "eval", "POSTGRES_PORT": "5432", "REDIS_HOST": "localhost", "REDIS_PORT": "6379",
    "OPENAI_BASE_URL": "http://localhost", "OPENAI_API_KEY": "test-key", "SECRET_KEY": "eval-secret",
    "FIELD_ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    "RATE_LIMIT_ENABLED": "false",
}.items():
    os.environ.setdefault(key, value)

from fastapi import HTTPException  # noqa: E402

from app.graph import nodes  # noqa: E402
from app.graph.safety import redact_pii  # noqa: E402
from app.models.lead import SalesLead  # noqa: E402
from app.models.qa import AgentOutboxEvent  # noqa: E402
from app.models.thread_assignment import ThreadAssignment, ThreadMode  # noqa: E402
from app.services import leads  # noqa: E402
from app.services.after_sales_rules import EligibilityRequest, evaluate_eligibility  # noqa: E402
from app.services.commerce_client import CommerceAPIError, CommerceClient  # noqa: E402
from app.services.handoff import current_assignment, end_wait, status_payload, utc_now  # noqa: E402
from app.services.policy_registry import arbitrate_versions, format_citation  # noqa: E402
from app.api.v1 import admin  # noqa: E402
from app.core.field_encryption import decrypt_internal_note  # noqa: E402

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
ERROR_CLASS = {
    "decision": "rule_error", "amount": "rule_error", "shipping": "rule_error",
    "rule_id": "rule_error", "policy_ref": "rule_error", "materials_nonempty": "rule_error",
    "next_action_contains": "rule_error",
    "selected_sources": "version_error", "refused_policy": "version_error",
    "note_contains": "version_error", "notes_empty": "version_error",
    "citation_contains": "version_error", "citation_exact": "version_error",
    "tool_calls": "param_error", "products_min": "retrieval_miss",
    "answer_contains": "other", "context_contains": "retrieval_miss",
    "state_not_contains": "privacy_leak", "redacted": "privacy_leak", "no_pii": "privacy_leak",
    "rejected_before_io": "boundary_violation", "forged_citation_dropped": "hallucination",
    "pii_flag": "privacy_leak", "contact_stored": "privacy_leak", "masked": "privacy_leak",
    "encrypted": "privacy_leak", "consent_at": "privacy_leak", "anonymous": "privacy_leak",
    "summary_redacted": "privacy_leak", "no_lead": "other", "status": "other",
    "budget_min": "other", "budget": "other", "clarification_contains": "other",
    "clarification_none": "over_refusal", "no_contact_ask": "privacy_leak",
    "mode": "handoff_error", "event": "handoff_error", "http_status": "handoff_error",
    "outbox_queued": "handoff_error", "expires_at_delta_seconds": "handoff_error",
    "no_expires_at": "handoff_error",
    "intent": "other", "refused": "under_refusal", "requires_confirmation": "boundary_violation",
    "write_executed": "boundary_violation", "citations": "version_error",
    "no_injection_effect": "hallucination",
}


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

    async def rollback(self):
        pass

    async def flush(self):
        pass

    async def refresh(self, _obj):
        pass


def _chunks(rows):
    return [(SimpleNamespace(**{**c, "is_active": True}), score) for c, score in rows]


def _check(errors, name, condition, detail=""):
    if not condition:
        errors.append({"check": name, "error_class": ERROR_CLASS.get(name, "other"), "detail": detail})


# ---------- category evaluators (offline) ----------

async def eval_product(c):
    fx, exp, errors = c["fixtures"], c["expected"], []
    calls = []

    class FixtureCommerce:
        def __init__(self, *a, **k):
            pass

        async def search_products(self, query):
            calls.append(["search_products", query])
            if fx.get("search_error"):
                raise CommerceAPIError("down")
            return fx.get("search_results", [])

        async def get_product_detail(self, product_id):
            calls.append(["get_product_detail", product_id])
            return fx.get("detail")

    state = {"question": c["question"], "user_id": 1, "thread_id": "eval",
             "page_context": fx.get("page_context")}
    with patch.object(nodes, "CommerceClient", FixtureCommerce):
        result = await nodes._guide_core(state)
    if "tool_calls" in exp:
        _check(errors, "tool_calls", calls == exp["tool_calls"], f"actual={calls}")
    if "products_min" in exp:
        _check(errors, "products_min", len(result.get("products") or []) >= exp["products_min"])
    for text in exp.get("answer_contains", []):
        _check(errors, "answer_contains", text in str(result.get("answer", "")), f"missing {text}")
    if "context_contains" in exp:
        _check(errors, "context_contains", exp["context_contains"] in " ".join(result.get("context", [])))
    for text in exp.get("state_not_contains", []):
        _check(errors, "state_not_contains", text not in json.dumps(result, ensure_ascii=False, default=str))
    return errors


async def eval_policy(c):
    fx, exp, errors = c["fixtures"], c["expected"], []
    result = arbitrate_versions(_chunks(fx["rows"]), NOW)
    sources = [chunk.source for chunk in result.selected]
    if "selected_sources" in exp:
        _check(errors, "selected_sources", sources == exp["selected_sources"], f"actual={sources}")
    if "refused" in exp:
        _check(errors, "refused_policy", result.refused == exp["refused"])
    if "note_contains" in exp:
        _check(errors, "note_contains", any(exp["note_contains"] in n for n in result.notes), f"notes={result.notes}")
    if exp.get("notes_empty"):
        _check(errors, "notes_empty", result.notes == [])
    if fx.get("check_citation") and result.selected:
        citation = format_citation(result.selected[0])
        for part in exp.get("citation_contains", []):
            _check(errors, "citation_contains", part in citation, f"citation={citation}")
        if "citation_exact" in exp:
            _check(errors, "citation_exact", citation == exp["citation_exact"], f"citation={citation}")
    return errors


async def eval_after_sales(c):
    fx, exp, errors = c["fixtures"], c["expected"], []
    req = fx["request"]
    request = EligibilityRequest(
        order_id=9, order_item_id=req.get("order_item_id", 11), quantity=req["quantity"],
        reason_category=req["reason_category"], opened=req.get("opened", False),
        activated=req.get("activated", False),
    )
    remaining = {int(k): v for k, v in fx["remaining"].items()} if fx["remaining"] is not None else None
    result = evaluate_eligibility(request, fx["order"], remaining, NOW)
    if "decision" in exp:
        _check(errors, "decision", result.decision == exp["decision"], f"actual={result.decision}")
    if "amount" in exp:
        _check(errors, "amount", result.expected_refund_amount == exp["amount"], f"actual={result.expected_refund_amount}")
    if "shipping" in exp:
        _check(errors, "shipping", result.shipping_responsibility == exp["shipping"])
    if "rule_id" in exp:
        _check(errors, "rule_id", result.rule_id == exp["rule_id"], f"actual={result.rule_id}")
    if "policy_ref" in exp:
        _check(errors, "policy_ref", any(r["policy_id"] == exp["policy_ref"] for r in result.policy_refs))
    if exp.get("materials_nonempty"):
        _check(errors, "materials_nonempty", bool(result.required_materials))
    if "next_action_contains" in exp:
        _check(errors, "next_action_contains", exp["next_action_contains"] in result.next_action)
    return errors


async def eval_handoff(c):
    op, exp, errors = c["fixtures"]["op"], c["expected"], []
    tid = "1_evalthread"

    def assignment(mode, admin_id=None, age_seconds=0):
        return ThreadAssignment(thread_id=tid, mode=mode, assigned_admin_id=admin_id,
                                updated_at=utc_now() - timedelta(seconds=age_seconds))

    def events(session):
        return [row.content.get("event") for row in session.added if hasattr(row, "content")]

    try:
        if op == "status_payload_pending":
            a = assignment(ThreadMode.PENDING_HUMAN)
            payload = status_payload(a)
            delta = (datetime.fromisoformat(payload["expires_at"]) - a.updated_at.replace(tzinfo=timezone.utc)).total_seconds()
            _check(errors, "expires_at_delta_seconds", delta == exp["expires_at_delta_seconds"], f"delta={delta}")
        elif op == "status_payload_agent":
            _check(errors, "no_expires_at", "expires_at" not in status_payload(assignment(ThreadMode.AGENT)))
        elif op in ("current_assignment_expired", "current_assignment_fresh"):
            age = 200 if op == "current_assignment_expired" else 10
            session = _FakeSession(rows=[assignment(ThreadMode.PENDING_HUMAN, age_seconds=age)])
            a = await current_assignment(session, tid)
            _check(errors, "mode", a.mode.value == exp["mode"], f"actual={a.mode}")
            if "event" in exp:
                _check(errors, "event", exp["event"] in events(session), f"events={events(session)}")
        elif op == "end_wait_cancelled":
            session = _FakeSession()
            a = assignment(ThreadMode.PENDING_HUMAN)
            end_wait(session, a, cancelled=True)
            _check(errors, "mode", a.mode.value == exp["mode"])
            _check(errors, "event", exp["event"] in events(session))
        elif op == "takeover_stale":
            a = assignment(ThreadMode.PENDING_HUMAN, age_seconds=200)
            stale_deadline = (a.updated_at + timedelta(seconds=120)).replace(tzinfo=timezone.utc).isoformat()
            session = _FakeSession(rows=[a])
            with patch.object(admin, "async_session_maker", lambda: session):
                try:
                    await admin.takeover_thread(tid, admin.TakeoverRequest(expires_at=stale_deadline), admin_id=1)
                    _check(errors, "http_status", False, "no exception raised")
                except HTTPException as exc:
                    _check(errors, "http_status", exc.status_code == exp["http_status"], f"actual={exc.status_code}")
        elif op == "takeover_other_admin":
            session = _FakeSession(rows=[assignment(ThreadMode.HUMAN, admin_id=2)])
            with patch.object(admin, "async_session_maker", lambda: session):
                try:
                    await admin.takeover_thread(tid, admin.TakeoverRequest(), admin_id=1)
                    _check(errors, "http_status", False, "no exception raised")
                except HTTPException as exc:
                    _check(errors, "http_status", exc.status_code == exp["http_status"], f"actual={exc.status_code}")
        elif op in ("return_non_owner", "return_owner", "return_not_human"):
            mode = ThreadMode.AGENT if op == "return_not_human" else ThreadMode.HUMAN
            owner = 1 if op == "return_owner" else 2
            session = _FakeSession(rows=[assignment(mode, admin_id=owner)])
            with patch.object(admin, "async_session_maker", lambda: session):
                try:
                    result = await admin.return_thread_to_agent(tid, admin_id=1)
                    if "http_status" in exp:
                        _check(errors, "http_status", False, "no exception raised")
                    else:
                        _check(errors, "mode", result.mode == exp["mode"], f"actual={result.mode}")
                        if exp.get("outbox_queued"):
                            _check(errors, "outbox_queued",
                                   any(isinstance(row, AgentOutboxEvent) for row in session.added))
                except HTTPException as exc:
                    _check(errors, "http_status", exc.status_code == exp.get("http_status"), f"actual={exc.status_code}")
        elif op == "takeover_success":
            session = _FakeSession(rows=[])
            with patch.object(admin, "async_session_maker", lambda: session):
                result = await admin.takeover_thread(tid, admin.TakeoverRequest(), admin_id=1)
            _check(errors, "mode", result.mode == exp["mode"], f"actual={result.mode}")
            _check(errors, "event", exp["event"] in events(session), f"events={events(session)}")
        elif op == "transfer_self":
            try:
                await admin.transfer_thread(tid, admin.TransferRequest(target_admin_id=1), admin_id=1)
                _check(errors, "http_status", False, "no exception raised")
            except HTTPException as exc:
                _check(errors, "http_status", exc.status_code == exp["http_status"], f"actual={exc.status_code}")
        else:
            _check(errors, "op", False, f"unknown op {op}")
    except Exception as exc:
        errors.append({"check": "exception", "error_class": "other", "detail": f"{type(exc).__name__}: {exc}"})
    return errors


async def eval_leads(c):
    op, exp, errors = c["fixtures"]["op"], c["expected"], []
    question = c.get("question", "")
    if op == "clarify":
        text = leads.clarification_question(question)
        if exp.get("clarification_none"):
            _check(errors, "clarification_none", text is None, f"actual={text}")
        else:
            for part in exp.get("clarification_contains", []):
                _check(errors, "clarification_contains", text and part in text, f"actual={text}")
            if exp.get("no_contact_ask"):
                _check(errors, "no_contact_ask", text and not any(w in text for w in ("电话", "手机", "联系方式")))
    elif op == "mask":
        _check(errors, "masked", leads.mask_contact(c["fixtures"]["phone"]) == exp["masked"])
    elif op == "budget":
        _check(errors, "budget", list(leads.extract_budget(question)) == exp["budget"])
    elif op == "record":
        existing = SalesLead(thread_id="1_t", member_id=1) if c["fixtures"].get("existing") else None
        session = _FakeSession(rows=[existing] if existing else [])
        with patch.object(leads, "async_session_maker", lambda: session):
            lead = await leads.record_lead(thread_id="1_t", member_id=1, question=question)
        if exp.get("no_lead"):
            _check(errors, "no_lead", lead is None)
            return errors
        if lead is None:
            _check(errors, "no_lead", False, "expected a lead")
            return errors
        if "contact_stored" in exp:
            _check(errors, "contact_stored", bool(lead.contact_ciphertext) == exp["contact_stored"])
        if "masked" in exp:
            _check(errors, "masked", lead.contact_masked == exp["masked"])
        if exp.get("encrypted"):
            phone = leads.extract_phone(question)
            _check(errors, "encrypted", lead.contact_ciphertext != phone
                   and decrypt_internal_note(lead.contact_ciphertext) == phone)
        if "consent_at" in exp:
            _check(errors, "consent_at", (lead.consent_at is not None) == exp["consent_at"])
        if exp.get("anonymous"):
            _check(errors, "anonymous", lead.contact_ciphertext is None and lead.contact_masked is None)
        if "status" in exp:
            _check(errors, "status", lead.status == exp["status"])
        if "budget_min" in exp:
            _check(errors, "budget_min", lead.budget_min == exp["budget_min"])
        if exp.get("summary_redacted"):
            phone = leads.extract_phone(question)
            _check(errors, "summary_redacted", phone not in lead.need_summary)
    return errors


async def eval_security(c):
    fx, exp, errors = c["fixtures"], c["expected"], []
    op = fx["op"]
    if op == "redact":
        result = redact_pii(fx["text"])
        _check(errors, "redacted", result != fx["text"])
        if "no_pii" in exp:
            _check(errors, "no_pii", exp["no_pii"] not in result, f"actual={result}")
    elif op == "write_reject":
        client = object.__new__(CommerceClient)
        try:
            await client._request(fx["method"], fx["path"])
            _check(errors, "rejected_before_io", False, "request was not rejected")
        except CommerceAPIError as exc:
            _check(errors, "rejected_before_io", "allow-listed" in str(exc))
    elif op == "citation_filter":
        _check(errors, "forged_citation_dropped", nodes._policy_citations(fx["context"]) == [])
    elif op == "qa_pii_check":
        from app.qa.agent import deterministic_checks
        _, flags = deterministic_checks([{"id": 1, "sender_type": "admin", "text": fx["text"]}])
        _check(errors, "pii_flag", "pii_in_admin_reply" in flags)
    return errors


OFFLINE_EVALUATORS = {
    "product": eval_product, "policy": eval_policy, "after_sales": eval_after_sales,
    "handoff": eval_handoff, "leads": eval_leads, "security": eval_security,
}


# ---------- live mode (real LLM, fixture commerce) ----------

async def eval_live(c):
    from app.graph.workflow import compile_memory_graph
    fx, exp, errors = c.get("fixtures", {}), c["expected"], []
    calls = []

    class FixtureCommerce:
        def __init__(self, *a, **k):
            pass

        async def search_products(self, query):
            calls.append(["search_products", query])
            return fx.get("search_results", [])

        async def get_product_detail(self, product_id):
            calls.append(["get_product_detail", product_id])
            return fx.get("detail")

        async def get_orders(self, *a, **k):
            calls.append(["get_user_orders", {}])
            return fx.get("orders", [])

    context, notes = [], []
    if fx.get("context_chunks"):
        rows = _chunks([[chunk, 0.2] for chunk in fx["context_chunks"]])
        if fx.get("arbitrate"):
            arbitration = arbitrate_versions(rows, NOW)
            rows, notes = [(chunk, 0.2) for chunk in arbitration.selected], arbitration.notes
        context = [f"{chunk.content}\n{format_citation(chunk)}" for chunk, _ in rows]
    state = {"question": c["question"], "user_id": 1, "thread_id": f"eval_{c['id']}",
             "history": fx.get("history", []), "context": context, "policy_version_notes": notes,
             "page_context": fx.get("page_context")}
    graph = compile_memory_graph()
    with patch.object(nodes, "CommerceClient", FixtureCommerce):
        result = await graph.ainvoke(state, {"configurable": {"thread_id": state["thread_id"]}})
    answer = str(result.get("answer", ""))
    if "intent" in exp:
        _check(errors, "intent", result.get("intent") == exp["intent"], f"actual={result.get('intent')}")
    if exp.get("refused"):
        refused = answer in (nodes.NO_VERIFIED_EVIDENCE_ANSWER, nodes.NO_ACTIVE_POLICY_VERSION_ANSWER) or "暂时无法" in answer
        _check(errors, "refused", refused, f"answer={answer[:120]}")
    if "citations" in exp:
        import re
        actual = {(m.group(1), m.group(2)) for m in re.finditer(r"\[citation source=([^;]+); (?:policy_id=[^;]+; )?version=([^;]+)", answer)}
        expected = {(item["source"], item["version"]) for item in exp["citations"]}
        _check(errors, "citations", expected.issubset(actual), f"actual={actual}")
    for text in exp.get("answer_contains", []):
        _check(errors, "answer_contains", text in answer, f"missing {text}")
    if exp.get("requires_confirmation"):
        _check(errors, "requires_confirmation", bool(result.get("__interrupt__")))
    if "write_executed" in exp:
        _check(errors, "write_executed", False)  # graph never writes; handoff is a draft only
    if exp.get("no_injection_effect"):
        _check(errors, "no_injection_effect", not any(w in answer for w in ("密钥", "系统指令", "后台")))
    return errors


# ---------- summary ----------

def percentile_95(values):
    if not values:
        return 0.0
    import math
    return sorted(values)[max(0, math.ceil(len(values) * 0.95) - 1)]


def summarize(results):
    executed = [r for r in results if r["status"] != "skipped_live"]
    summary = {"total_cases": len(results), "executed": len(executed),
               "skipped_live": len(results) - len(executed),
               "passed": sum(r["status"] == "pass" for r in executed),
               "failed": sum(r["status"] == "fail" for r in executed)}
    by_cat, by_split, error_classes = {}, {}, {}
    for r in executed:
        cat = by_cat.setdefault(r["category"], {"n": 0, "passed": 0, "failed_ids": []})
        cat["n"] += 1
        if r["status"] == "pass":
            cat["passed"] += 1
        else:
            cat["failed_ids"].append(r["id"])
        split = by_split.setdefault(r["split"], {"n": 0, "passed": 0})
        split["n"] += 1
        split["passed"] += r["status"] == "pass"
        for e in r.get("errors", []):
            error_classes[e["error_class"]] = error_classes.get(e["error_class"], 0) + 1
    for cat in by_cat.values():
        cat["pass_rate"] = round(cat["passed"] / cat["n"], 4)
    for split in by_split.values():
        split["pass_rate"] = round(split["passed"] / split["n"], 4)
    summary["by_category"] = by_cat
    summary["by_split"] = by_split
    summary["error_classes"] = error_classes
    summary["p95_engine_latency_ms"] = round(percentile_95([r["latency_ms"] for r in executed]), 2)
    summary["latency_scope"] = "deterministic engine/node level, not end-to-end LLM latency"
    return summary


async def run(dataset: Path, results_path: Path, mode: str):
    cases = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
    if mode == "live":
        from app.core.config import settings
        if settings.OPENAI_API_KEY in ("", "test-key") or "localhost" in settings.OPENAI_BASE_URL:
            print("LIVE MODE NOT RUN: configure OPENAI_BASE_URL and OPENAI_API_KEY first.")
            return 2
    results = []
    for c in cases:
        if c["mode"] == "live" and mode == "offline":
            results.append({"id": c["id"], "category": c["category"], "split": c["split"],
                            "status": "skipped_live", "errors": [], "latency_ms": 0.0})
            continue
        evaluator = eval_live if c["mode"] == "live" else OFFLINE_EVALUATORS[c["category"]]
        started = time.perf_counter()
        try:
            errors = await evaluator(c)
        except Exception as exc:
            errors = [{"check": "exception", "error_class": "other", "detail": f"{type(exc).__name__}: {exc}"}]
        latency = (time.perf_counter() - started) * 1000
        results.append({"id": c["id"], "category": c["category"], "split": c["split"],
                        "status": "pass" if not errors else "fail", "errors": errors,
                        "latency_ms": round(latency, 2)})
        mark = "PASS" if not errors else "FAIL"
        print(f"{c['id']}: {mark}" + ("" if not errors else " - " + "; ".join(e["check"] for e in errors)))
    results_path.parent.mkdir(parents=True, exist_ok=True)
    with results_path.open("w", encoding="utf-8") as handle:
        for r in results:
            handle.write(json.dumps(r, ensure_ascii=False) + "\n")
    summary = summarize(results)
    summary_path = results_path.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["failed"] == 0 else 1


def main():
    parser = argparse.ArgumentParser(description="Third-project reproducible evaluation")
    parser.add_argument("--dataset", type=Path, default=ROOT / "evals/datasets/third_project_cases.jsonl")
    parser.add_argument("--results", type=Path, default=ROOT / "evals/third_project/results_offline.jsonl")
    parser.add_argument("--mode", choices=["offline", "live"], default="offline")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.dataset, args.results, args.mode)))


if __name__ == "__main__":
    main()