"""回执受理迁移领域服务（v1 旧协议 / v2 新协议并存）。

核心约束（来自迁移回执核验契约）：

1. 受理与实际交接是两件事：
   - 受理（acceptance）只代表网关收下回执、给出受理凭据；
   - 实际交接（delivery/handover）是否发生、能否重新提交，只能由独立执行端核实。
2. 旧接口 ``POST /api/callback`` 与新接口 ``POST /api/callback/v2/receipts``
   对同一笔回执产生同一受理凭据（受理编号），旧客户端的成功/失败字段保持不变。
3. 跨版本重复提交同一有效回执只记一次结案：以原回执编号幂等，重复提交返回原受理。
4. 返回成功前必须留下「原回执编号 ↔ 实际采用轮次」的可核对关系。
5. 发下一份租约前必须查实上一轮结果已完成交接，未交接不得开新轮次。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.store import store

ACCEPTANCE_TABLE = "receipt_acceptance"
DELIVERY_TABLE = "delivery_fact"
ROUND_TABLE = "lease_round"
CALLBACK_TABLE = "callback"

# 受理生命周期：已受理（网关已收下）→ 已交接（执行端证实交付、结案完成）。
STATUS_ACCEPTED = "已受理"
STATUS_HANDED_OVER = "已交接"
# 原接收资格失效后，受理号仍可用于继续交接，但不能再凭它提交新回执。
ELIGIBILITY_VALID = "有效"
ELIGIBILITY_VOID = "已失效"

# 旧协议字段别名：旧客户端可能用中文业务字段，也可能用英文下划线字段。
_ALIASES = {
    "receipt_no": ["receipt_no", "receiptNo", "回执编号", "原回执编号", "callback_id"],
    "lease_no": ["lease_no", "leaseNo", "关联租约", "租约编号", "lease_id"],
    "request_id": ["request_id", "requestId", "原请求编号", "请求编号", "request_no"],
    "result": ["result", "回执状态", "结案结果", "status", "outcome"],
    "round_no": ["round_no", "roundNo", "租约轮次", "轮次", "round"],
    "worker_id": ["worker_id", "workerId", "执行器编号", "负责人", "worker"],
    "remark": ["remark", "附注", "备注", "note"],
}

_SUCCESS_TOKENS = {"success", "succeeded", "ok", "true", "成功", "已成功", "完成"}
_FAILURE_TOKENS = {"fail", "failed", "failure", "error", "false", "失败", "未成功"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(r.get("id", 0)) for r in rows), default=0) + 1


def _pick(payload: dict[str, Any], key: str) -> Any:
    """从扁平请求或旧协议 ``{values: {...}}`` 包裹里按别名取字段。"""
    for name in _ALIASES[key]:
        if name in payload and payload[name] not in (None, ""):
            return payload[name]
    values = payload.get("values")
    if isinstance(values, dict):
        for name in _ALIASES[key]:
            if name in values and values[name] not in (None, ""):
                return values[name]
    return None


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def normalize_result(value: Any) -> str:
    """把旧协议各种成功/失败写法归一化，但原值仍保留在回执清单里。"""
    token = _text(value).casefold()
    if token in _SUCCESS_TOKENS:
        return "成功"
    if token in _FAILURE_TOKENS:
        return "失败"
    return _text(value) or "成功"


class ReceiptMigrationService:
    """无状态领域服务，所有状态都落在 store 的三张迁移表 + 回执清单里。"""

    # ------------------------------------------------------------------
    # 只读查询
    # ------------------------------------------------------------------
    def find_acceptance_by_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        return next(
            (
                row
                for row in store.rows(ACCEPTANCE_TABLE)
                if row.get("原回执编号") == receipt_no
            ),
            None,
        )

    def find_acceptance_by_no(self, accept_no: str) -> dict[str, Any] | None:
        return next(
            (
                row
                for row in store.rows(ACCEPTANCE_TABLE)
                if row.get("受理编号") == accept_no
            ),
            None,
        )

    def latest_delivery(self, lease_no: str) -> dict[str, Any] | None:
        facts = [
            row
            for row in store.rows(DELIVERY_TABLE)
            if row.get("关联租约") == lease_no
        ]
        return facts[-1] if facts else None

    def list_rounds(self, lease_no: str) -> list[dict[str, Any]]:
        return [
            row
            for row in store.rows(ROUND_TABLE)
            if row.get("租约编号") == lease_no
        ]

    def open_round(self, lease_no: str) -> dict[str, Any] | None:
        return next(
            (
                row
                for row in self.list_rounds(lease_no)
                if row.get("轮次状态") != "已交接"
            ),
            None,
        )

    # ------------------------------------------------------------------
    # 租约轮次
    # ------------------------------------------------------------------
    def _round_seq(self, lease_no: str, rounds: list[dict[str, Any]]) -> int:
        used = [int(r.get("序号", 0)) for r in rounds]
        return (max(used) + 1) if used else 1

    def ensure_open_round(
        self, snapshot: dict[str, list[dict[str, Any]]], lease_no: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """返回该租约当前应采用的轮次；上一轮未交接时拒绝开新轮次。"""
        rounds = [
            row
            for row in snapshot[ROUND_TABLE]
            if row.get("租约编号") == lease_no
        ]
        open_row = next(
            (row for row in rounds if row.get("轮次状态") != "已交接"), None
        )
        if open_row is not None:
            return open_row, None
        seq = self._round_seq(lease_no, rounds)
        row = {
            "id": _next_id(snapshot[ROUND_TABLE]),
            "租约编号": lease_no,
            "序号": seq,
            "轮次编号": f"{lease_no}#R{seq}",
            "轮次状态": "待交接",
            "受理编号": "",
            "回执编号": "",
            "开始时间": _now(),
            "交接时间": "",
        }
        snapshot[ROUND_TABLE].append(row)
        return row, None

    # ------------------------------------------------------------------
    # 受理（v1 / v2 共用同一套内核，保证同一受理凭据）
    # ------------------------------------------------------------------
    def accept(
        self, payload: dict[str, Any], protocol: str
    ) -> tuple[dict[str, Any] | None, str, str]:
        """受理一笔回执。

        返回 ``(受理记录, 错误信息, 错误码)``；成功时错误信息为空。
        幂等键是原回执编号：同一回执跨版本重复提交只返回首次受理，不重复结案。
        """
        receipt_no = _text(_pick(payload, "receipt_no"))
        lease_no = _text(_pick(payload, "lease_no"))
        request_id = _text(_pick(payload, "request_id")) or lease_no
        if not receipt_no:
            return None, "缺少原回执编号（receipt_no/回执编号）", "missing_receipt_no"
        if not lease_no:
            return None, "缺少关联租约（lease_no/关联租约）", "missing_lease_no"
        result = normalize_result(_pick(payload, "result"))
        worker_id = _text(_pick(payload, "worker_id"))
        remark = _text(_pick(payload, "remark"))

        with store.edit_many(
            [ACCEPTANCE_TABLE, DELIVERY_TABLE, ROUND_TABLE, CALLBACK_TABLE]
        ) as snapshot:
            # 1) 幂等：原回执编号已受理过，直接返回原受理，不再记一次结案。
            existing = next(
                (
                    row
                    for row in snapshot[ACCEPTANCE_TABLE]
                    if row.get("原回执编号") == receipt_no
                ),
                None,
            )
            if existing is not None:
                existing["提交历史"].append(
                    {"protocol": protocol, "time": _now(), "duplicate": True}
                )
                return existing, "", ""

            # 2) 确定实际采用轮次：上一轮未交接时不允许开新轮次。
            round_row, round_err = self.ensure_open_round(snapshot, lease_no)
            if round_err is not None:
                return None, round_err, "round_blocked"

            # 3) 同一轮次只能被一笔有效回执结案；新回执须改用原受理号继续交接。
            claimed = next(
                (
                    row
                    for row in snapshot[ACCEPTANCE_TABLE]
                    if row.get("采用轮次") == round_row["轮次编号"]
                    and row.get("受理状态") in (STATUS_ACCEPTED, STATUS_HANDED_OVER)
                ),
                None,
            )
            if claimed is not None:
                return (
                    None,
                    f"轮次 {round_row['轮次编号']} 已由受理 {claimed['受理编号']} 结案，"
                    f"请凭原受理号继续交接，不能重复受理新回执",
                    "round_already_accepted",
                )

            # 4) 交付事实只能来自独立执行端：网关不臆测是否已交付。
            delivery = self.latest_delivery(lease_no)
            delivered = bool(delivery and delivery.get("已交付"))
            resubmittable = bool(delivery and delivery.get("可重新提交"))

            accept_no = f"ACCP-{receipt_no}"
            acceptance = {
                "id": _next_id(snapshot[ACCEPTANCE_TABLE]),
                "受理编号": accept_no,
                "原回执编号": receipt_no,
                "原请求编号": request_id,
                "关联租约": lease_no,
                "采用轮次": round_row["轮次编号"],
                "轮次序号": round_row["序号"],
                "结案结果": result,
                "受理协议": protocol,
                # 执行端已证实交付时，受理即核实原交付并直接结案（不要求再交付一次）。
                "受理状态": STATUS_HANDED_OVER if delivered else STATUS_ACCEPTED,
                "接收资格": ELIGIBILITY_VALID,
                "执行端已交付": delivered,
                "可重新提交": resubmittable,
                "执行器编号": worker_id,
                "受理时间": _now(),
                "交接时间": _now() if delivered else "",
                "交付事实编号": delivery.get("id") if delivery else None,
                "提交历史": [
                    {"protocol": protocol, "time": _now(), "duplicate": False}
                ],
                "附注": remark,
            }
            snapshot[ACCEPTANCE_TABLE].append(acceptance)

            # 5) 回写回执清单（通用 callback 模块），保留旧字段与原值。
            callback_row = {
                "id": _next_id(snapshot[CALLBACK_TABLE]),
                "回执编号": receipt_no,
                "关联租约": lease_no,
                "回执状态": result,
                "回执时间": acceptance["受理时间"],
                "负责人": worker_id,
                "附注": remark or f"受理凭据 {accept_no}，采用轮次 {round_row['轮次编号']}",
                "status": "已确认" if delivered else "待确认",
                "pending": not delivered,
                "abnormal": False,
                # 迁移可核对关系：原回执编号 ↔ 实际采用轮次 ↔ 受理凭据。
                "受理凭据": accept_no,
                "原回执编号": receipt_no,
                "实际采用轮次": round_row["轮次编号"],
                "受理协议": protocol,
                "交接状态": STATUS_HANDED_OVER if delivered else STATUS_ACCEPTED,
                "交接时间": acceptance["交接时间"],
            }
            snapshot[CALLBACK_TABLE].append(callback_row)
            acceptance["callback_id"] = callback_row["id"]

            # 6) 轮次挂上受理凭据；已交付则轮次同步结案。
            round_row["受理编号"] = accept_no
            round_row["回执编号"] = receipt_no
            if delivered:
                round_row["轮次状态"] = "已交接"
                round_row["交接时间"] = acceptance["交接时间"]

            return acceptance, "", ""

    # ------------------------------------------------------------------
    # 独立执行端上报交付事实（是否交付、能否重送只能由这里核实）
    # ------------------------------------------------------------------
    def report_delivery(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str, str]:
        lease_no = _text(_pick(payload, "lease_no"))
        if not lease_no:
            return None, "缺少关联租约（lease_no/关联租约）", "missing_lease_no"
        delivered = bool(payload.get("delivered", payload.get("已交付", False)))
        resubmittable = bool(
            payload.get("resubmittable", payload.get("可重新提交", not delivered))
        )
        worker_id = _text(_pick(payload, "worker_id"))
        request_id = _text(_pick(payload, "request_id")) or lease_no

        with store.edit_many(
            [DELIVERY_TABLE, ACCEPTANCE_TABLE, ROUND_TABLE, CALLBACK_TABLE]
        ) as snapshot:
            fact = {
                "id": _next_id(snapshot[DELIVERY_TABLE]),
                "关联租约": lease_no,
                "原请求编号": request_id,
                "执行器编号": worker_id,
                "已交付": delivered,
                "可重新提交": resubmittable,
                "清理确认时间": _now(),
                "上报时间": _now(),
            }
            snapshot[DELIVERY_TABLE].append(fact)

            # 执行端证实已交付：受理记录自动核实并完成交接，不再要求执行端再交付。
            acceptance = next(
                (
                    row
                    for row in snapshot[ACCEPTANCE_TABLE]
                    if row.get("关联租约") == lease_no
                    and row.get("受理状态") == STATUS_ACCEPTED
                ),
                None,
            )
            if acceptance is not None and delivered:
                self._close_handover(snapshot, acceptance, fact)
            elif acceptance is not None:
                # 执行端证实未交付：原接收资格失效，但受理号保留可继续交接。
                acceptance["接收资格"] = ELIGIBILITY_VOID
                acceptance["可重新提交"] = resubmittable
                acceptance["执行端已交付"] = False
                acceptance["交付事实编号"] = fact["id"]
            return fact, "", ""

    def _close_handover(
        self,
        snapshot: dict[str, list[dict[str, Any]]],
        acceptance: dict[str, Any],
        fact: dict[str, Any],
    ) -> None:
        """把受理记录、租约轮次、回执清单一起标记为交接完成（结案）。"""
        acceptance["受理状态"] = STATUS_HANDED_OVER
        acceptance["执行端已交付"] = True
        acceptance["可重新提交"] = False
        acceptance["交接时间"] = _now()
        acceptance["交付事实编号"] = fact["id"]

        round_row = next(
            (
                row
                for row in snapshot[ROUND_TABLE]
                if row.get("轮次编号") == acceptance.get("采用轮次")
            ),
            None,
        )
        if round_row is not None:
            round_row["轮次状态"] = "已交接"
            round_row["交接时间"] = acceptance["交接时间"]

        callback_row = next(
            (
                row
                for row in snapshot[CALLBACK_TABLE]
                if row.get("回执编号") == acceptance.get("原回执编号")
            ),
            None,
        )
        if callback_row is not None:
            callback_row["status"] = "已确认"
            callback_row["pending"] = False
            callback_row["交接状态"] = STATUS_HANDED_OVER
            callback_row["交接时间"] = acceptance["交接时间"]

    # ------------------------------------------------------------------
    # 凭原受理号继续交接（C37：受理但执行端证实未交付后补交结果）
    # ------------------------------------------------------------------
    def handover_by_acceptance(
        self, accept_no: str
    ) -> tuple[dict[str, Any] | None, str, str]:
        with store.edit_many(
            [ACCEPTANCE_TABLE, DELIVERY_TABLE, ROUND_TABLE, CALLBACK_TABLE]
        ) as snapshot:
            acceptance = next(
                (
                    row
                    for row in snapshot[ACCEPTANCE_TABLE]
                    if row.get("受理编号") == accept_no
                ),
                None,
            )
            if acceptance is None:
                return None, f"受理编号 {accept_no} 不存在", "acceptance_not_found"
            if acceptance["受理状态"] == STATUS_HANDED_OVER:
                return acceptance, "", ""  # 幂等：已交接直接返回。

            delivery = self.latest_delivery(acceptance["关联租约"])
            if not delivery or not delivery.get("已交付"):
                return (
                    None,
                    "独立执行端尚未证实结果交付，不能办理交接；请先由执行端上报交付事实",
                    "delivery_not_confirmed",
                )

            # 原接收资格已失效也允许凭原受理号继续交接；交接后资格保持失效、结案成立。
            self._close_handover(snapshot, acceptance, delivery)
            return acceptance, "", ""

    # ------------------------------------------------------------------
    # 发下一份租约：必须查实上一轮已完成交接
    # ------------------------------------------------------------------
    def issue_next_lease(
        self, lease_no: str
    ) -> tuple[dict[str, Any] | None, str, str]:
        with store.edit_many([ROUND_TABLE, ACCEPTANCE_TABLE, DELIVERY_TABLE]):
            rounds = self.list_rounds(lease_no)
            if not rounds:
                return (
                    None,
                    f"租约 {lease_no} 还没有任何轮次，先受理一份回执再发放下一份租约",
                    "no_round",
                )
            pending = [r for r in rounds if r.get("轮次状态") != "已交接"]
            if pending:
                return (
                    None,
                    f"上一轮结果尚未完成交接（待交接轮次：{pending[0]['轮次编号']}），"
                    "查实执行端交付后才能发放下一份租约",
                    "previous_round_open",
                )
            seq = self._round_seq(lease_no, rounds)
            row = {
                "id": _next_id(store.rows(ROUND_TABLE)),
                "租约编号": lease_no,
                "序号": seq,
                "轮次编号": f"{lease_no}#R{seq}",
                "轮次状态": "待交接",
                "受理编号": "",
                "回执编号": "",
                "开始时间": _now(),
                "交接时间": "",
            }
            store.rows(ROUND_TABLE).append(row)
            return row, "", ""

    # ------------------------------------------------------------------
    # 兼容查询：同时看到「原确认（受理）」与「实际交付（执行端事实）」两笔事实
    # ------------------------------------------------------------------
    def compatibility_view(self, accept_no: str) -> dict[str, Any] | None:
        acceptance = self.find_acceptance_by_no(accept_no)
        if acceptance is None:
            return None
        delivery = self.latest_delivery(acceptance["关联租约"])
        return {
            "受理编号": acceptance["受理编号"],
            "原回执编号": acceptance["原回执编号"],
            "原请求编号": acceptance["原请求编号"],
            "关联租约": acceptance["关联租约"],
            "采用轮次": acceptance["采用轮次"],
            "受理协议": acceptance["受理协议"],
            "受理状态": acceptance["受理状态"],
            "接收资格": acceptance["接收资格"],
            "受理时间": acceptance["受理时间"],
            "交接时间": acceptance["交接时间"],
            "原确认事实": dict(acceptance),
            "实际交付事实": dict(delivery) if delivery else None,
            "两笔事实齐备": bool(
                delivery and delivery.get("已交付")
                and acceptance["受理状态"] == STATUS_HANDED_OVER
            ),
        }


receipt_service = ReceiptMigrationService()
