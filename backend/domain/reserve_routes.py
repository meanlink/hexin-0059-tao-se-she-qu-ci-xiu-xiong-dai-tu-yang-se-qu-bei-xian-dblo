from fastapi import APIRouter, Depends, Query

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain import reserve
from domain.contracts import CardCompletionIn, ReceiptIn, RecomputeIn

router = APIRouter(tags=["Reserve consolidation / 领线合算与完工回执"])


# --------------------------------------------------------------------------- #
# 领线单（跨批合算快照）。/reserve-plans 与 /lining-requisitions、/requisitions
# 为同一资源的等价路径，便于按“领线单”口径对账。
# --------------------------------------------------------------------------- #

@router.post("/reserve-plans/recompute")
@router.post("/lining-requisitions/recompute")
@router.post("/requisitions/recompute")
def recompute(body: RecomputeIn | None = None, user=Depends(allow("operator", "admin"))):
    target = body.target_probability if body is not None else reserve.TARGET_PROBABILITY
    with transaction() as conn:
        return reserve.recompute(conn, user["id"], target)


@router.get("/reserve-plans/current")
@router.get("/lining-requisitions/current")
@router.get("/requisitions/current")
def current_plan(_user=Depends(allow())):
    with transaction() as conn:
        return reserve.current_or_refresh(conn)


@router.get("/reserve-plans")
@router.get("/lining-requisitions")
@router.get("/requisitions")
def list_plans(limit: int = Query(20, ge=1, le=100), _user=Depends(allow())):
    with transaction() as conn:
        return reserve.list_plans(conn, limit)


@router.get("/reserve-plans/{code}")
@router.get("/lining-requisitions/{code}")
@router.get("/requisitions/{code}")
def plan_detail(code: str, _user=Depends(allow())):
    with transaction() as conn:
        plan = reserve.lookup_requisition(conn, code)
    if plan is None:
        raise DomainError(404, "Reserve requisition (领线单) not found")
    return plan


@router.get("/lining-cards/{item}/requisition")
def card_requisition(item: int, _user=Depends(allow())):
    with transaction() as conn:
        plan = reserve.plan_for_card_id(conn, item)
    if plan is None:
        raise DomainError(404, "No consolidated requisition snapshot for this batch")
    return plan


# --------------------------------------------------------------------------- #
# 完工回执：幂等登记 / 查询，收到回执才移出该批并重算
# --------------------------------------------------------------------------- #

@router.post("/completion-receipts", status_code=201)
def create_receipt(body: ReceiptIn, user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return reserve.submit_receipt(conn, body, user["id"])


@router.get("/completion-receipts/{receipt_code}")
def receipt_detail(receipt_code: str, _user=Depends(allow())):
    with transaction() as conn:
        return reserve.get_receipt(conn, receipt_code)


@router.post("/lining-cards/{item}/completion")
def complete_card(item: int, body: CardCompletionIn, user=Depends(allow("operator", "admin"))):
    receipt = ReceiptIn(receipt_code=body.receipt_code, card_id=item, note=body.note)
    with transaction() as conn:
        return reserve.submit_receipt(conn, receipt, user["id"])
