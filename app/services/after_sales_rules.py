"""Deterministic after-sales eligibility rules (P0-3).

The engine is a pure function over read-only commerce data. It never calls a
write API and never asks an LLM to judge eligibility or compute money. Java
commerce keeps its own preview/confirm validation; this layer gates the
preview *before* any action token exists, and states the governing policy
version for every decision.

Policy references match ``data/policies/`` frontmatter (policy_id + version).
Monetary math uses Decimal on the order line's ``realAmount`` (per-unit paid
amount after promotion allocation) — the same basis Java recomputes at
confirmation, so the previewed amount can never be model-invented.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

REASON_NO_REASON = "no_reason"
REASON_QUALITY = "quality"
REASON_STORE_FAULT = "store_fault"
VALID_REASON_CATEGORIES = {REASON_NO_REASON, REASON_QUALITY, REASON_STORE_FAULT}

# mall order status: 0 pending payment, 1 pending shipment, 2 shipped,
# 3 received, 4 completed, 5 closed. Java refund-lines allow {1, 2, 3}.
REFUNDABLE_ORDER_STATUSES = {1, 2, 3}
NO_REASON_WINDOW_DAYS = 7
QUALITY_RETURN_WINDOW_DAYS = 7
QUALITY_EXCHANGE_WINDOW_DAYS = 15
PRESUMED_RECEIPT_DAYS = 7  # XC-RNR v2: no receipt record -> delivery + 7 days

QUALITY_MATERIALS = ["故障现象清晰照片或视频（能复现故障）", "商品 SN/IMEI 号照片", "订单号"]
STORE_FAULT_MATERIALS = ["错发/漏发/破损照片", "外包装与面单照片"]


def _ref(policy_id: str, version: str, section: str) -> dict[str, str]:
    return {"policy_id": policy_id, "version": version, "section": section}


RNR_REF = _ref("XC-RNR", "v2", "时间窗")
OPENED_REF = _ref("XC-OPENED", "v2", "不适用七天无理由的拆封/使用情形")
QUAL_REF = _ref("XC-QUAL", "v1", "受理时限")
WAR_REF = _ref("XC-WAR", "v1", "保修期限")
FEE_STORE_REF = _ref("XC-FEE", "v1", "店铺承担运费的情形")
FEE_CUSTOMER_REF = _ref("XC-FEE", "v1", "顾客承担运费的情形")
AMOUNT_REF = _ref("XC-RNR", "v2", "申请与退款时效")


@dataclass
class EligibilityRequest:
    order_id: int
    order_item_id: int
    quantity: int
    reason_category: str = REASON_NO_REASON
    opened: bool = False
    activated: bool = False


@dataclass
class EligibilityResult:
    eligible: bool
    decision: str  # allow_preview | need_materials | reject | route_human
    rule_id: str
    reasons: list[str] = field(default_factory=list)
    policy_refs: list[dict] = field(default_factory=list)
    required_materials: list[str] = field(default_factory=list)
    next_action: str = ""
    expected_refund_amount: Optional[str] = None
    shipping_responsibility: Optional[str] = None  # store | customer
    evaluated_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "decision": self.decision,
            "rule_id": self.rule_id,
            "reasons": self.reasons,
            "policy_refs": self.policy_refs,
            "required_materials": self.required_materials,
            "next_action": self.next_action,
            "expected_refund_amount": self.expected_refund_amount,
            "shipping_responsibility": self.shipping_responsibility,
            "evaluated_at": self.evaluated_at,
        }


def parse_commerce_time(value: Any) -> Optional[datetime]:
    """Accept ISO-8601 strings or epoch seconds/milliseconds from Java JSON."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _receipt_time(order: dict) -> Optional[datetime]:
    received = parse_commerce_time(order.get("receiveTime"))
    if received:
        return received
    delivered = parse_commerce_time(order.get("deliveryTime"))
    if delivered:
        return delivered + timedelta(days=PRESUMED_RECEIPT_DAYS)
    return None


def _result(decision: str, rule_id: str, reasons: list[str], refs: list[dict], *,
            eligible: bool = False, materials: Optional[list[str]] = None,
            next_action: str = "", amount: Optional[str] = None,
            shipping: Optional[str] = None, now: Optional[datetime] = None) -> EligibilityResult:
    return EligibilityResult(
        eligible=eligible, decision=decision, rule_id=rule_id, reasons=reasons,
        policy_refs=refs, required_materials=materials or [], next_action=next_action,
        expected_refund_amount=amount, shipping_responsibility=shipping,
        evaluated_at=(now or datetime.now(timezone.utc)).isoformat(),
    )


def evaluate_eligibility(request: EligibilityRequest, order: dict,
                         remaining_by_item: Optional[dict[int, int]],
                         now: datetime) -> EligibilityResult:
    """Apply rules R3 (line/quantity) -> status -> R1/R2 (windows) -> R4 (amount) -> R5 (fee).

    ``remaining_by_item`` comes from the Java refund-lines read projection;
    ``None`` means the projection is unavailable and the engine fails closed
    to a human route instead of guessing remaining quantity.
    """
    if request.reason_category not in VALID_REASON_CATEGORIES:
        return _result("route_human", "R0-CATEGORY", ["退款原因类别无法识别，需人工核实。"], [],
                       next_action="转人工客服选择售后类型。", now=now)
    if not isinstance(request.quantity, int) or request.quantity < 1:
        return _result("reject", "R3-LINE-QUANTITY", ["退款数量必须为正整数。"], [AMOUNT_REF],
                       next_action="核对退款数量后重新预览。", now=now)

    items = [item for item in order.get("orderItemList", []) if isinstance(item, dict)]
    item = next((it for it in items if it.get("id") == request.order_item_id), None)
    if item is None:
        return _result("reject", "R3-LINE-QUANTITY", ["订单行不属于该订单，只能退对应订单行。"], [AMOUNT_REF],
                       next_action="在订单服务中选择本订单的商品行。", now=now)
    if remaining_by_item is None:
        return _result("route_human", "R3-LINE-QUANTITY", ["可退数量投影暂不可用，无法核实剩余可退数量。"], [AMOUNT_REF],
                       next_action="稍后重试或转人工客服核实。", now=now)
    remaining = remaining_by_item.get(request.order_item_id)
    if remaining is None:
        return _result("reject", "R3-LINE-QUANTITY", ["该订单行当前不可退（状态或金额不满足商城可退条件）。"], [AMOUNT_REF],
                       next_action="在订单服务中核对可退订单行。", now=now)
    if request.quantity > remaining:
        return _result("reject", "R3-LINE-QUANTITY",
                       [f"退款数量 {request.quantity} 超过剩余可退数量 {remaining}。"], [AMOUNT_REF],
                       next_action="按剩余可退数量重新预览。", now=now)

    status = order.get("status")
    if status == 0:
        return _result("reject", "R1-NO-REASON-WINDOW", ["待付款订单无需退款，请使用取消订单流程。"], [RNR_REF],
                       next_action="在订单服务中预览取消订单。", now=now)
    if status not in REFUNDABLE_ORDER_STATUSES:
        return _result("route_human", "R1-NO-REASON-WINDOW",
                       [f"订单状态 {status} 不在自助退款范围（待发货/已发货/已收货）。"], [RNR_REF],
                       next_action="转人工客服核实订单状态。", now=now)

    receipt = _receipt_time(order)
    days_since_receipt = (now - receipt).days if receipt else None

    if request.reason_category == REASON_NO_REASON:
        if request.opened or request.activated:
            return _result("reject", "R1-NO-REASON-WINDOW",
                           ["已拆封/已激活的 3C 商品不适用七天无理由退货（XC-OPENED 现行版）。"],
                           [OPENED_REF, RNR_REF],
                           next_action="如属质量问题，请按质量问题申请（不受拆封限制）；否则转人工核实。", now=now)
        if days_since_receipt is not None and days_since_receipt > NO_REASON_WINDOW_DAYS:
            return _result("reject", "R1-NO-REASON-WINDOW",
                           [f"已超过签收后 {NO_REASON_WINDOW_DAYS} 天无理由退货时间窗。"], [RNR_REF],
                           next_action="如属质量问题，按 XC-QUAL 时限申请；否则转人工协商。", now=now)
        window_note = ("尚未签收/发货，按发货前退款处理。" if days_since_receipt is None
                       else f"签收后第 {days_since_receipt} 天，在 {NO_REASON_WINDOW_DAYS} 天时间窗内。")
        shipping, fee_ref = "customer", FEE_CUSTOMER_REF
        materials: list[str] = []
        rule_id = "R1-NO-REASON-WINDOW"
        reasons = [window_note]
        refs = [RNR_REF, OPENED_REF, fee_ref]
    elif request.reason_category == REASON_QUALITY:
        materials = list(QUALITY_MATERIALS)
        shipping, fee_ref = "store", FEE_STORE_REF
        rule_id = "R2-QUALITY-WINDOW"
        if days_since_receipt is not None and days_since_receipt > QUALITY_EXCHANGE_WINDOW_DAYS:
            return _result("reject", rule_id,
                           [f"签收已超过 {QUALITY_EXCHANGE_WINDOW_DAYS} 天，退换货受理期已过，进入保修流程。"],
                           [QUAL_REF, WAR_REF, fee_ref],
                           next_action="按 XC-WAR 申请保修维修；人为损坏不在保修范围。", now=now)
        if days_since_receipt is not None and days_since_receipt > QUALITY_RETURN_WINDOW_DAYS:
            return _result("reject", rule_id,
                           [f"签收第 {days_since_receipt} 天，超过 {QUALITY_RETURN_WINDOW_DAYS} 天退货期，仍在 {QUALITY_EXCHANGE_WINDOW_DAYS} 天换货期内。"],
                           [QUAL_REF, fee_ref],
                           next_action="申请换货或维修（转人工受理）；不接受直接退款预览。", now=now)
        reasons = ["签收 7 日内性能故障可退货；需补充质量凭证。"]
        refs = [QUAL_REF, fee_ref]
    else:  # store_fault
        materials = list(STORE_FAULT_MATERIALS)
        shipping, fee_ref = "store", FEE_STORE_REF
        rule_id = "R2-QUALITY-WINDOW"
        reasons = ["错发/漏发/运输破损属店铺责任，往返运费由店铺承担。"]
        refs = [_ref("XC-FEE", "v1", "店铺承担运费的情形"), QUAL_REF]

    # R4: amount is computed from the order line's paid unit price, never by a model.
    raw_amount = item.get("realAmount")
    try:
        unit_paid = Decimal(str(raw_amount))
    except (InvalidOperation, TypeError, ValueError):
        return _result("route_human", "R4-AMOUNT", ["订单行实付单价缺失或非法，无法确定性计算退款金额。"], [AMOUNT_REF],
                       next_action="转人工客服核对订单行金额。", now=now)
    amount = (unit_paid * request.quantity).quantize(Decimal("0.01"))
    if amount <= 0:
        return _result("reject", "R4-AMOUNT", ["退款金额必须大于 0。"], [AMOUNT_REF],
                       next_action="核对订单行实付金额。", now=now)

    return _result("allow_preview", rule_id, reasons, refs + [AMOUNT_REF],
                   eligible=True, materials=materials,
                   next_action="可发起退款预览；预览不产生任何写操作，须用户显式确认后才创建售后申请。",
                   amount=str(amount), shipping=shipping, now=now)