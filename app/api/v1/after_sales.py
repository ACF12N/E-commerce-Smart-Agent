"""After-sales eligibility endpoint (P0-3): deterministic rules, read-only.

The BFF calls this before creating any refund preview. Ownership is enforced
by Java commerce through the member's own token — a member can never evaluate
another member's order. The endpoint performs no write operation and produces
no action token; preview/confirm remain the Java action boundary.
"""
import logging
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.core.database import async_session_maker  # noqa: F401  (kept for parity with chat router imports)
from app.core.rate_limit import check_rate_limit
from app.core.security import get_commerce_member_id, require_bff_secret
from app.services.after_sales_rules import EligibilityRequest, evaluate_eligibility
from app.services.commerce_client import CommerceAPIError, CommerceClient

router = APIRouter()
LOGGER = logging.getLogger(__name__)


class EligibilityBody(BaseModel):
    order_id: int = Field(..., gt=0)
    order_item_id: int = Field(..., gt=0)
    quantity: int = Field(..., ge=1, le=999)
    reason_category: Literal["no_reason", "quality", "store_fault"] = "no_reason"
    opened: bool = False
    activated: bool = False


@router.post("/after-sales/eligibility")
async def after_sales_eligibility(
    body: EligibilityBody,
    http_request: Request,
    current_user_id: int = Depends(get_commerce_member_id),
    _: None = Depends(require_bff_secret),
    commerce_access_token: Optional[str] = Header(default=None, alias="X-Commerce-Access-Token"),
):
    """Evaluate refund eligibility with the deterministic rule layer (no writes)."""
    await check_rate_limit(f"eligibility:{current_user_id}")
    trace_id = getattr(http_request.state, "trace_id", None)
    try:
        commerce = CommerceClient(commerce_access_token or "", trace_id)
        order = await commerce.get_order(body.order_id)
    except CommerceAPIError:
        # Java resolves ownership from the authenticated principal; a foreign
        # or missing order is indistinguishable and must stay that way.
        LOGGER.warning("After-sales eligibility denied: order not accessible",
                       extra={"trace_id": trace_id, "outcome": "not_found_or_forbidden"})
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Order not found or not available to this member")
    try:
        lines = await commerce.get_refund_lines(body.order_id)
        remaining = {int(line["orderItemId"]): int(line["remaining"])
                     for line in lines if isinstance(line, dict)}
    except (CommerceAPIError, KeyError, TypeError, ValueError):
        remaining = None  # fail closed to route_human inside the engine
    request = EligibilityRequest(
        order_id=body.order_id, order_item_id=body.order_item_id, quantity=body.quantity,
        reason_category=body.reason_category, opened=body.opened, activated=body.activated,
    )
    result = evaluate_eligibility(request, order, remaining, datetime.now(timezone.utc))
    LOGGER.info("After-sales eligibility evaluated",
                extra={"trace_id": trace_id, "decision": result.decision, "rule_id": result.rule_id})
    return result.as_dict()