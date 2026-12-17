"""P0-3 after-sales eligibility rules and write-guardrail regression.

Engine tests are pure (fixed clock). Endpoint tests bypass FastAPI DI and
inject a fake commerce client; ownership is enforced by Java through the
member token, so a foreign order must surface as an indistinguishable 404.
Java-side preview/confirm guardrails are asserted as source contracts (the
repo's established pattern) and stay untouched by this project.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.services.after_sales_rules import EligibilityRequest, evaluate_eligibility
from app.services.commerce_client import CommerceAPIError, CommerceClient

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


def _order(*, status=3, received_days_ago=3.0, delivered_days_ago=None,
           real_amount="3899.00", purchased=1, item_id=11):
    order = {
        "id": 9, "orderSn": "SN20261210001", "status": status, "payAmount": "3899.00",
        "orderItemList": [{"id": item_id, "productId": 2, "productName": "星潮手机 X1",
                           "productQuantity": purchased, "realAmount": real_amount}],
    }
    if received_days_ago is not None:
        order["receiveTime"] = _iso(received_days_ago)
    if delivered_days_ago is not None:
        order["deliveryTime"] = _iso(delivered_days_ago)
    return order


def _req(**overrides):
    base = dict(order_id=9, order_item_id=11, quantity=1, reason_category="no_reason")
    base.update(overrides)
    return EligibilityRequest(**base)


def _evaluate(order=None, remaining=None, request=None):
    return evaluate_eligibility(
        request or _req(),
        order if order is not None else _order(),
        {11: 1} if remaining is None else remaining,
        NOW,
    )


# ---------- R1: 7-day no-reason window ----------

def test_no_reason_within_window_allows_preview_with_customer_fee():
    result = _evaluate()
    assert result.decision == "allow_preview" and result.eligible
    assert result.expected_refund_amount == "3899.00"
    assert result.shipping_responsibility == "customer"
    assert any(ref["policy_id"] == "XC-RNR" and ref["version"] == "v2" for ref in result.policy_refs)
    assert "确认" in result.next_action  # preview never writes; confirmation required


def test_no_reason_outside_window_rejects():
    result = _evaluate(order=_order(received_days_ago=10))
    assert result.decision == "reject" and not result.eligible
    assert result.rule_id == "R1-NO-REASON-WINDOW"


def test_opened_or_activated_blocks_no_reason_per_current_policy():
    for flag in ({"opened": True}, {"activated": True}):
        result = _evaluate(request=_req(**flag))
        assert result.decision == "reject"
        assert any(ref["policy_id"] == "XC-OPENED" and ref["version"] == "v2" for ref in result.policy_refs)


def test_pending_payment_routes_to_cancellation_not_refund():
    result = _evaluate(order=_order(status=0, received_days_ago=None))
    assert result.decision == "reject"
    assert "取消订单" in result.next_action


def test_pre_shipment_no_reason_is_allowed():
    result = _evaluate(order=_order(status=1, received_days_ago=None))
    assert result.decision == "allow_preview"


def test_completed_order_routes_human():
    result = _evaluate(order=_order(status=4, received_days_ago=None))
    assert result.decision == "route_human"


def test_receipt_presumption_delivery_plus_seven_days():
    # Delivered 5 days ago, no receipt record -> presumed receipt in the future.
    assert _evaluate(order=_order(received_days_ago=None, delivered_days_ago=5)).decision == "allow_preview"
    # Delivered 20 days ago -> presumed receipt 13 days ago -> window exceeded.
    assert _evaluate(order=_order(received_days_ago=None, delivered_days_ago=20)).decision == "reject"


# ---------- R2: quality / store fault ----------

def test_quality_within_seven_days_allows_with_materials_and_store_fee():
    result = _evaluate(request=_req(reason_category="quality"))
    assert result.decision == "allow_preview"
    assert result.shipping_responsibility == "store"
    assert result.required_materials  # evidence requirements are explicit
    assert any(ref["policy_id"] == "XC-QUAL" for ref in result.policy_refs)


def test_quality_day8_to_15_routes_to_exchange_not_refund():
    result = _evaluate(order=_order(received_days_ago=10), request=_req(reason_category="quality"))
    assert result.decision == "reject"
    assert "换货" in result.next_action


def test_quality_beyond_fifteen_days_routes_to_warranty():
    result = _evaluate(order=_order(received_days_ago=20), request=_req(reason_category="quality"))
    assert result.decision == "reject"
    assert any(ref["policy_id"] == "XC-WAR" for ref in result.policy_refs)


def test_opened_does_not_block_quality_claim():
    result = _evaluate(request=_req(reason_category="quality", opened=True, activated=True))
    assert result.decision == "allow_preview"


def test_store_fault_allows_beyond_no_reason_window():
    result = _evaluate(order=_order(received_days_ago=30), request=_req(reason_category="store_fault"))
    assert result.decision == "allow_preview"
    assert result.shipping_responsibility == "store"


def test_unknown_category_routes_human():
    result = _evaluate(request=_req(reason_category="changed_my_mind"))
    assert result.decision == "route_human"


# ---------- R3: order line / quantity ----------

def test_foreign_order_item_rejected():
    result = _evaluate(request=_req(order_item_id=999))
    assert result.decision == "reject" and result.rule_id == "R3-LINE-QUANTITY"


def test_quantity_above_remaining_rejected():
    result = _evaluate(order=_order(purchased=3), remaining={11: 2}, request=_req(quantity=3))
    assert result.decision == "reject"
    assert "剩余可退数量" in result.reasons[0]


def test_zero_quantity_rejected():
    assert _evaluate(request=_req(quantity=0)).decision == "reject"


def test_missing_remaining_projection_fails_closed_to_human():
    result = evaluate_eligibility(_req(), _order(), None, NOW)
    assert result.decision == "route_human"


def test_item_absent_from_refund_lines_rejected():
    result = _evaluate(remaining={})
    assert result.decision == "reject"


# ---------- R4: deterministic amount ----------

def test_amount_is_unit_paid_times_quantity_with_allocation():
    result = _evaluate(order=_order(real_amount="1999.50", purchased=2),
                       remaining={11: 2}, request=_req(quantity=2))
    assert result.expected_refund_amount == "3999.00"


def test_missing_real_amount_routes_human_never_guesses():
    order = _order()
    del order["orderItemList"][0]["realAmount"]
    assert _evaluate(order=order).decision == "route_human"


def test_zero_or_invalid_amount_never_allows_preview():
    assert _evaluate(order=_order(real_amount="0")).decision == "reject"
    assert _evaluate(order=_order(real_amount="abc")).decision == "route_human"


# ---------- read-only boundary ----------

def test_refund_lines_is_allow_listed_read_and_writes_stay_rejected():
    client = object.__new__(CommerceClient)
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path))
        return [{"orderItemId": 11, "remaining": 2}]

    client._request = request
    import asyncio
    assert asyncio.run(client.get_refund_lines(9)) == [{"orderItemId": 11, "remaining": 2}]
    assert calls == [("GET", "/agent/commerce/orders/9/refund-lines")]
    # The real allow-list (unmocked) must reject write paths before network IO.
    unmocked = object.__new__(CommerceClient)
    with pytest.raises(CommerceAPIError):
        asyncio.run(unmocked._request("POST", "/agent/commerce/actions/refund/preview"))
    with pytest.raises(CommerceAPIError):
        asyncio.run(unmocked._request("POST", "/agent/commerce/actions/refund/confirm"))


# ---------- endpoint behavior ----------

def _endpoint_env(monkeypatch, *, order=None, lines=None, order_error=False, lines_error=False):
    from app.api.v1 import after_sales as module

    class FakeCommerce:
        def __init__(self, token, trace_id=None):
            self.token = token

        async def get_order(self, order_id):
            if order_error:
                raise CommerceAPIError("not found")
            return order if order is not None else _order()

        async def get_refund_lines(self, order_id):
            if lines_error:
                raise CommerceAPIError("unavailable")
            return lines if lines is not None else [{"orderItemId": 11, "remaining": 1}]

    monkeypatch.setattr(module, "CommerceClient", FakeCommerce)
    monkeypatch.setattr(module, "check_rate_limit", AsyncMock())
    return module


def _call(module, body=None):
    request = SimpleNamespace(state=SimpleNamespace(trace_id="trace-1"))
    return module.after_sales_eligibility(
        body or module.EligibilityBody(order_id=9, order_item_id=11, quantity=1),
        request, current_user_id=1, _=None, commerce_access_token="member-token",
    )


@pytest.mark.asyncio
async def test_endpoint_allows_eligible_preview(monkeypatch):
    module = _endpoint_env(monkeypatch)
    result = await _call(module)
    assert result["decision"] == "allow_preview"
    assert result["expected_refund_amount"] == "3899.00"


@pytest.mark.asyncio
async def test_endpoint_foreign_order_is_indistinguishable_404(monkeypatch):
    module = _endpoint_env(monkeypatch, order_error=True)
    with pytest.raises(HTTPException) as error:
        await _call(module)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_endpoint_refund_lines_outage_fails_closed(monkeypatch):
    module = _endpoint_env(monkeypatch, lines_error=True)
    result = await _call(module)
    assert result["decision"] == "route_human"
    assert not result["eligible"]


def test_endpoint_body_cannot_carry_a_member_identity():
    from app.api.v1.after_sales import EligibilityBody
    fields = set(EligibilityBody.model_fields)
    assert not fields & {"member_id", "user_id", "memberId", "userId"}


# ---------- Java write-guardrail contracts (unchanged upstream code) ----------

def test_java_confirm_keeps_idempotency_expiry_snapshot_and_amount_recheck():
    source = (ROOT / "apps/commerce-java/mall-portal/src/main/java/com/macro/mall/portal/service/impl/AgentRefundActionServiceImpl.java").read_text(encoding="utf-8")
    assert "Refund preview has expired or was already used" in source
    assert "Order changed. Request a new preview." in source
    assert "Refund amount changed. Request a new preview." in source
    assert "request.idempotencyKey().equals(action.get(\"idempotency_key\"))" in source
    assert "Isolation.SERIALIZABLE" in source
    assert "member_id=?" in source  # ownership bound to the authenticated member


def test_bff_preview_gate_is_fail_closed_and_precedes_java_preview():
    source = (ROOT / "apps/agent-bff-ts/src/app/api/refund/preview/route.ts").read_text(encoding="utf-8")
    gate_pos = source.index("/api/v1/after-sales/eligibility")
    preview_pos = source.index("/agent/commerce/actions/refund/preview")
    assert gate_pos < preview_pos  # rules run before any preview token exists
    assert "eligibility_unavailable" in source and "503" in source
    assert "eligibility_denied" in source and "409" in source
    assert 'eligibility.decision !== "allow_preview"' in source
    assert "...javaBody" in source  # gate-only fields are not forwarded to Java