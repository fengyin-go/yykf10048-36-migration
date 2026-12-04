"""回执受理迁移路由：旧协议 /api/callback 与 v2 受理接口并存。

- 旧客户端继续打 ``POST /api/callback``，成功/失败字段仍是 ``ok`` / ``message``；
- 新执行器打 ``POST /api/callback/v2/receipts``，拿到与旧接口相同的受理凭据；
- 独立执行端用 executor 端点上报交付事实（是否交付、能否重送只认执行端）；
- 兼容查询把「原确认（受理）」和「实际交付（执行端事实）」两笔事实一起返回。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.receipt import receipt_service

router = APIRouter(prefix="/api/callback", tags=["回执受理迁移"])


class ReceiptPayload(BaseModel):
    """v2 回执请求；同时兼容旧协议的中文/别名字段。"""

    receipt_no: str | None = None
    lease_no: str | None = None
    request_id: str | None = None
    result: str | None = "成功"
    round_no: str | None = None
    worker_id: str | None = None
    remark: str | None = None
    # 旧客户端可能仍用 {values: {...}} 包裹。
    values: dict[str, Any] | None = None

    model_config = {"extra": "allow"}


class DeliveryPayload(BaseModel):
    lease_no: str | None = None
    request_id: str | None = None
    worker_id: str | None = None
    delivered: bool = False
    resubmittable: bool | None = None
    values: dict[str, Any] | None = None

    model_config = {"extra": "allow"}


def _flatten(payload: BaseModel) -> dict[str, Any]:
    data = payload.model_dump(exclude_none=True)
    values = data.pop("values", None)
    if isinstance(values, dict):
        for key, value in values.items():
            data.setdefault(key, value)
    return data


def _acceptance_credential(acceptance: dict[str, Any]) -> dict[str, Any]:
    """两版接口共用的同一受理凭据视图。"""
    return {
        "accept_no": acceptance["受理编号"],
        "receipt_no": acceptance["原回执编号"],
        "request_id": acceptance["原请求编号"],
        "lease_no": acceptance["关联租约"],
        "adopted_round": acceptance["采用轮次"],
        "round_seq": acceptance["轮次序号"],
        "result": acceptance["结案结果"],
        "accept_status": acceptance["受理状态"],
        "eligibility": acceptance["接收资格"],
        "worker_delivered": acceptance["执行端已交付"],
        "resubmittable": acceptance["可重新提交"],
        "handed_over": acceptance["受理状态"] == "已交接",
        "accepted_at": acceptance["受理时间"],
        "handed_over_at": acceptance["交接时间"],
    }


@router.post("")
def accept_legacy(payload: dict[str, Any]) -> dict[str, Any]:
    """旧协议受理端点：成功/失败字段 ``ok`` / ``message`` 保持不变。"""
    acceptance, error, code = receipt_service.accept(payload, protocol="v1")
    if acceptance is None:
        return {
            "ok": False,
            "message": error,
            "error_code": code,
            "entry": None,
        }
    return {
        "ok": True,
        "message": "回执已受理",
        "error_code": None,
        # 原成功/失败字段与受理凭据同时存在，旧客户端只读 ok/message 即可。
        "entry": _acceptance_credential(acceptance),
        "受理编号": acceptance["受理编号"],
        "回执编号": acceptance["原回执编号"],
        "关联租约": acceptance["关联租约"],
        "回执状态": acceptance["结案结果"],
        "实际采用轮次": acceptance["采用轮次"],
        "受理协议": "v1",
    }


@router.post("/v2/receipts")
def accept_v2(payload: ReceiptPayload) -> dict[str, Any]:
    """v2 回执受理接口：与旧接口产生同一受理凭据。"""
    acceptance, error, code = receipt_service.accept(_flatten(payload), protocol="v2")
    if acceptance is None:
        raise HTTPException(status_code=409, detail={"message": error, "error_code": code})
    credential = _acceptance_credential(acceptance)
    return {
        "ok": True,
        "message": "回执已受理",
        "protocol": "v2",
        # 过渡期返回成功前就带上原回执编号 ↔ 实际采用轮次的可核对关系。
        "trace": {
            "receipt_no": acceptance["原回执编号"],
            "adopted_round": acceptance["采用轮次"],
            "accept_no": acceptance["受理编号"],
            "request_id": acceptance["原请求编号"],
            "duplicate": any(
                item.get("duplicate") for item in acceptance.get("提交历史", [])
            ),
        },
        "credential": credential,
        # 与旧接口同一受理凭据，字段名也保留一份中文映射。
        "受理编号": acceptance["受理编号"],
        "实际采用轮次": acceptance["采用轮次"],
    }


@router.get("/v2/receipts/{accept_no}")
def get_receipt(accept_no: str) -> dict[str, Any]:
    """按受理编号查受理凭据与当前交接状态。"""
    acceptance = receipt_service.find_acceptance_by_no(accept_no)
    if acceptance is None:
        raise HTTPException(status_code=404, detail=f"受理编号 {accept_no} 不存在")
    return {"ok": True, "credential": _acceptance_credential(acceptance)}


@router.post("/v2/executor/delivery")
def report_delivery(payload: DeliveryPayload) -> dict[str, Any]:
    """独立执行端上报交付事实：是否已交付、是否可重新提交只以执行端为准。"""
    fact, error, code = receipt_service.report_delivery(_flatten(payload))
    if fact is None:
        raise HTTPException(status_code=400, detail={"message": error, "error_code": code})
    return {
        "ok": True,
        "message": "执行端交付事实已记录",
        "delivery_fact": fact,
    }


@router.post("/v2/acceptances/{accept_no}/handover")
def handover(accept_no: str) -> dict[str, Any]:
    """凭原受理号继续交接（执行端证实交付后结案）。"""
    acceptance, error, code = receipt_service.handover_by_acceptance(accept_no)
    if acceptance is None:
        raise HTTPException(status_code=409, detail={"message": error, "error_code": code})
    return {
        "ok": True,
        "message": "交接完成，租约轮次结案",
        "credential": _acceptance_credential(acceptance),
    }


@router.post("/v2/leases/{lease_no}/next")
def next_lease(lease_no: str) -> dict[str, Any]:
    """发下一份租约前查实上一轮结果已完成交接。"""
    row, error, code = receipt_service.issue_next_lease(lease_no)
    if row is None:
        raise HTTPException(status_code=409, detail={"message": error, "error_code": code})
    return {"ok": True, "message": "上一轮交接已查实，发放下一份租约", "round": row}


@router.get("/v2/acceptances/{accept_no}/compat")
def compat_view(accept_no: str) -> dict[str, Any]:
    """兼容查询：同时返回原确认（受理）与实际交付（执行端）两笔事实。"""
    view = receipt_service.compatibility_view(accept_no)
    if view is None:
        raise HTTPException(status_code=404, detail=f"受理编号 {accept_no} 不存在")
    return {"ok": True, "view": view}
