# 回执受理 v1/v2 迁移契约测试
# 覆盖：旧协议字段兼容、同一受理凭据、跨版本幂等只记一次结案、
# 受理与实际交接分离、独立执行端核实、租约轮次顺序、C36/C37 两条主线。
from __future__ import annotations

from app.services.receipt import (
    ACCEPTANCE_TABLE,
    CALLBACK_TABLE,
    DELIVERY_TABLE,
    ROUND_TABLE,
    ELIGIBILITY_VALID,
    ELIGIBILITY_VOID,
    STATUS_ACCEPTED,
    STATUS_HANDED_OVER,
)
from app.store import store


# ---------------------------------------------------------------------------
# 1. 旧协议契约：成功/失败字段保持，旧客户端登记并确认
# ---------------------------------------------------------------------------
class TestLegacyContract:
    def test_legacy_success_fields_preserved(self, client, clean_tables):
        resp = client.post(
            "/api/callback",
            json={
                "回执编号": "CALL-C01",
                "关联租约": "LEAS-C01",
                "原请求编号": "REQ-C01",
                "回执状态": "成功",
                "负责人": "executor-old",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        # 旧客户端读取的成功字段与字段名保持原样。
        assert body["ok"] is True
        assert body["message"] == "回执已受理"
        assert body["回执编号"] == "CALL-C01"
        assert body["回执状态"] == "成功"
        assert body["关联租约"] == "LEAS-C01"
        # 成功前已留下原回执编号 ↔ 实际采用轮次的可核对关系。
        assert body["实际采用轮次"] == "LEAS-C01#R1"
        assert body["受理编号"].startswith("ACCP-")

    def test_legacy_failure_fields_preserved(self, client, clean_tables):
        resp = client.post(
            "/api/callback",
            json={
                "values": {
                    "receipt_no": "CALL-F01",
                    "lease_no": "LEAS-F01",
                    "result": "失败",
                }
            },
        )
        body = resp.json()
        # 失败回执也是受理成功（受理 ≠ 交接），失败值原样保留。
        assert body["ok"] is True
        assert body["回执状态"] == "失败"

    def test_legacy_missing_receipt_no(self, client, clean_tables):
        resp = client.post("/api/callback", json={"lease_no": "LEAS-X"})
        body = resp.json()
        assert body["ok"] is False
        assert "缺少原回执编号" in body["message"]
        assert body["error_code"] == "missing_receipt_no"
        assert body["entry"] is None

    def test_english_alias_fields(self, client, clean_tables):
        resp = client.post(
            "/api/callback",
            json={
                "receipt_no": "CALL-E01",
                "lease_no": "LEAS-E01",
                "request_id": "REQ-E01",
                "result": "success",
                "worker_id": "WORK-9",
            },
        )
        body = resp.json()
        assert body["ok"] is True
        assert body["entry"]["result"] == "成功"
        assert body["entry"]["request_id"] == "REQ-E01"


# ---------------------------------------------------------------------------
# 2. v2 接口与旧接口共享同一受理凭据
# ---------------------------------------------------------------------------
class TestV2Contract:
    def test_v2_returns_credential_and_trace(self, client, clean_tables):
        resp = client.post(
            "/api/callback/v2/receipts",
            json={
                "receipt_no": "CALL-V21",
                "lease_no": "LEAS-V21",
                "request_id": "REQ-V21",
                "result": "成功",
                "worker_id": "WORK-2",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["protocol"] == "v2"
        # 可核对关系：原回执编号 + 实际采用轮次 + 受理编号。
        assert body["trace"] == {
            "receipt_no": "CALL-V21",
            "adopted_round": "LEAS-V21#R1",
            "accept_no": "ACCP-CALL-V21",
            "request_id": "REQ-V21",
            "duplicate": False,
        }
        assert body["credential"]["accept_no"] == "ACCP-CALL-V21"
        assert body["credential"]["handed_over"] is False

    def test_same_credential_across_versions(self, client, clean_tables):
        v1 = client.post(
            "/api/callback",
            json={"receipt_no": "CALL-SAME", "lease_no": "LEAS-SAME"},
        ).json()
        v2 = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-SAME", "lease_no": "LEAS-SAME"},
        ).json()
        # 两版接口对同一回执给出同一受理凭据。
        assert v1["受理编号"] == v2["credential"]["accept_no"] == "ACCP-CALL-SAME"
        # 第二次是重复提交，标记为 duplicate，且仍返回成功。
        assert v2["trace"]["duplicate"] is True


# ---------------------------------------------------------------------------
# 3. 跨版本重复提交有效回执只记一次结案
# ---------------------------------------------------------------------------
class TestIdempotency:
    def test_duplicate_accepted_once(self, client, clean_tables):
        payload = {"receipt_no": "CALL-DUP", "lease_no": "LEAS-DUP"}
        client.post("/api/callback", json=payload)
        client.post("/api/callback/v2/receipts", json=payload)
        client.post("/api/callback", json=payload)

        rows = store.rows(ACCEPTANCE_TABLE)
        matching = [r for r in rows if r["原回执编号"] == "CALL-DUP"]
        assert len(matching) == 1  # 只记一次受理/结案
        record = matching[0]
        assert len(record["提交历史"]) == 3
        assert sum(1 for h in record["提交历史"] if not h["duplicate"]) == 1

    def test_second_distinct_receipt_same_round_rejected(self, client, clean_tables):
        client.post(
            "/api/callback",
            json={"receipt_no": "CALL-A", "lease_no": "LEAS-R"},
        )
        resp = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-B", "lease_no": "LEAS-R"},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["error_code"] == "round_already_accepted"

    def test_duplicate_keeps_original_round(self, client, clean_tables):
        first = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-K", "lease_no": "LEAS-K"},
        ).json()
        second = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-K", "lease_no": "LEAS-K"},
        ).json()
        assert second["credential"]["adopted_round"] == "LEAS-K#R1"
        assert first["credential"]["adopted_round"] == second["credential"]["adopted_round"]


# ---------------------------------------------------------------------------
# 4. C36 主线：旧协议受理 → 执行端交付并清理后断线 → 新版重送不要求再交付
# ---------------------------------------------------------------------------
class TestC36LateCleanup:
    def test_c36_full_flow(self, client, clean_tables):
        # 过渡服务接受旧客户端登记并确认，原成功字段保持。
        legacy = client.post(
            "/api/callback",
            json={
                "receipt_no": "CALL-C36",
                "lease_no": "LEAS-C36",
                "request_id": "REQ-C36",
                "result": "成功",
                "worker_id": "WORK-C36",
            },
        )
        assert legacy.json()["ok"] is True
        accept_no = legacy.json()["受理编号"]

        # 已由过渡服务确认的 C36 用 v2 重送，可查到原受理编号与当时租约轮次。
        resend = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-C36", "lease_no": "LEAS-C36"},
        ).json()
        assert resend["trace"]["duplicate"] is True
        assert resend["credential"]["accept_no"] == accept_no
        assert resend["credential"]["adopted_round"] == "LEAS-C36#R1"
        assert resend["credential"]["handed_over"] is False

        # 独立执行端已经交付结果并清理后断线：执行端上报交付事实。
        delivery = client.post(
            "/api/callback/v2/executor/delivery",
            json={
                "lease_no": "LEAS-C36",
                "worker_id": "WORK-C36",
                "delivered": True,
                "resubmittable": False,
            },
        )
        assert delivery.status_code == 200
        assert delivery.json()["delivery_fact"]["已交付"] is True

        # 换成新版重送：不能再要求执行端交付一次，直接核实原交付、完成交接。
        again = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-C36", "lease_no": "LEAS-C36"},
        ).json()
        cred = again["credential"]
        assert cred["handed_over"] is True
        assert cred["worker_delivered"] is True
        assert cred["resubmittable"] is False
        assert cred["accept_status"] == STATUS_HANDED_OVER

        # 核实原交付后可办理下一份租约（上一轮已交接，允许开 R2）。
        nxt = client.post("/api/callback/v2/leases/LEAS-C36/next")
        assert nxt.status_code == 200
        assert nxt.json()["round"]["轮次编号"] == "LEAS-C36#R2"

    def test_c36_cannot_issue_next_lease_before_handover(self, client, clean_tables):
        client.post(
            "/api/callback",
            json={"receipt_no": "CALL-C36B", "lease_no": "LEAS-C36B"},
        )
        # 执行端还没证实交付，发下一份租约必须被拒绝。
        blocked = client.post("/api/callback/v2/leases/LEAS-C36B/next")
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["error_code"] == "previous_round_open"


# ---------------------------------------------------------------------------
# 5. C37 主线：已受理但执行端证实未交付，凭原受理号继续交接
# ---------------------------------------------------------------------------
class TestC37Undelivered:
    def test_c37_full_flow(self, client, clean_tables):
        # C37 已受理。
        accepted = client.post(
            "/api/callback/v2/receipts",
            json={
                "receipt_no": "CALL-C37",
                "lease_no": "LEAS-C37",
                "request_id": "REQ-C37",
                "result": "成功",
            },
        ).json()
        accept_no = accepted["credential"]["accept_no"]
        assert accepted["credential"]["eligibility"] == ELIGIBILITY_VALID

        # 执行端证实未交付：结果还没交接，且可重新提交。
        client.post(
            "/api/callback/v2/executor/delivery",
            json={
                "lease_no": "LEAS-C37",
                "delivered": False,
                "resubmittable": True,
            },
        )

        detail = client.get(f"/api/callback/v2/receipts/{accept_no}").json()["credential"]
        assert detail["handed_over"] is False
        assert detail["resubmittable"] is True
        # 之前的接收资格不再有效。
        assert detail["eligibility"] == ELIGIBILITY_VOID

        # 新回执不能再占用该轮次（资格失效），只能凭原受理号继续交接。
        rejected = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-C37-NEW", "lease_no": "LEAS-C37"},
        )
        assert rejected.status_code == 409

        # 执行端随后把刚才的结果真正交付。
        client.post(
            "/api/callback/v2/executor/delivery",
            json={"lease_no": "LEAS-C37", "delivered": True, "resubmittable": False},
        )

        # 执行端证实已交付会自动核实并结案；显式 handover 幂等返回。
        hand = client.post(f"/api/callback/v2/acceptances/{accept_no}/handover")
        assert hand.status_code == 200
        assert hand.json()["credential"]["handed_over"] is True

        # 兼容查询仍能看到原确认与实际交付两笔事实。
        compat = client.get(
            f"/api/callback/v2/acceptances/{accept_no}/compat"
        ).json()["view"]
        assert compat["原确认事实"]["受理编号"] == accept_no
        assert compat["实际交付事实"] is not None
        assert compat["实际交付事实"]["已交付"] is True
        assert compat["两笔事实齐备"] is True
        # 资格保持失效，但结案成立。
        assert compat["接收资格"] == ELIGIBILITY_VOID
        assert compat["受理状态"] == STATUS_HANDED_OVER

        # 交接完成后才能发下一份租约。
        nxt = client.post("/api/callback/v2/leases/LEAS-C37/next")
        assert nxt.status_code == 200
        assert nxt.json()["round"]["序号"] == 2

    def test_c37_handover_blocked_without_executor_delivery(self, client, clean_tables):
        accepted = client.post(
            "/api/callback",
            json={"receipt_no": "CALL-C37X", "lease_no": "LEAS-C37X"},
        ).json()
        accept_no = accepted["受理编号"]
        # 执行端从未证实交付，交接必须被拒绝。
        resp = client.post(f"/api/callback/v2/acceptances/{accept_no}/handover")
        assert resp.status_code == 409
        assert resp.json()["detail"]["error_code"] == "delivery_not_confirmed"


# ---------------------------------------------------------------------------
# 6. 受理与实际交接是两件事 + 回执清单回写
# ---------------------------------------------------------------------------
class TestAcceptanceVsHandover:
    def test_acceptance_does_not_imply_handover(self, client, clean_tables):
        client.post(
            "/api/callback",
            json={"receipt_no": "CALL-SEP", "lease_no": "LEAS-SEP"},
        )
        acceptance = next(
            r for r in store.rows(ACCEPTANCE_TABLE) if r["原回执编号"] == "CALL-SEP"
        )
        # 受理存在，但没有任何执行端交付事实。
        assert acceptance["受理状态"] == STATUS_ACCEPTED
        assert store.rows(DELIVERY_TABLE) == []

    def test_callback_list_records_trace_relation(self, client, clean_tables):
        client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-LIST", "lease_no": "LEAS-LIST", "result": "成功"},
        )
        row = next(
            r for r in store.rows(CALLBACK_TABLE) if r["回执编号"] == "CALL-LIST"
        )
        # 结案结果回写回执清单，并带可核对关系。
        assert row["回执状态"] == "成功"
        assert row["受理凭据"] == "ACCP-CALL-LIST"
        assert row["原回执编号"] == "CALL-LIST"
        assert row["实际采用轮次"] == "LEAS-LIST#R1"
        assert row["交接状态"] == STATUS_ACCEPTED
        assert row["pending"] is True

        client.post(
            "/api/callback/v2/executor/delivery",
            json={"lease_no": "LEAS-LIST", "delivered": True},
        )
        row = next(
            r for r in store.rows(CALLBACK_TABLE) if r["回执编号"] == "CALL-LIST"
        )
        assert row["status"] == "已确认"
        assert row["pending"] is False
        assert row["交接状态"] == STATUS_HANDED_OVER

    def test_generic_callback_get_still_works(self, client, clean_tables):
        # 通用资源路由的 GET /api/callback 列表不受新 POST 端点影响。
        resp = client.get("/api/callback")
        assert resp.status_code == 200
        assert "items" in resp.json()


# ---------------------------------------------------------------------------
# 7. 租约轮次顺序：上一轮不交接，下一轮不开
# ---------------------------------------------------------------------------
class TestLeaseRoundOrdering:
    def test_rounds_advance_only_after_handover(self, client, clean_tables):
        client.post(
            "/api/callback",
            json={"receipt_no": "CALL-O1", "lease_no": "LEAS-O"},
        )
        # R1 未交接，同租约的新回执拿不到 R2，只能复用 R1（且因已被占用而拒绝）。
        blocked = client.post(
            "/api/callback",
            json={"receipt_no": "CALL-O2", "lease_no": "LEAS-O"},
        )
        assert blocked.json()["ok"] is False
        assert blocked.json()["error_code"] == "round_already_accepted"

        client.post(
            "/api/callback/v2/executor/delivery",
            json={"lease_no": "LEAS-O", "delivered": True},
        )
        nxt = client.post("/api/callback/v2/leases/LEAS-O/next").json()
        assert nxt["round"]["轮次编号"] == "LEAS-O#R2"

        second = client.post(
            "/api/callback/v2/receipts",
            json={"receipt_no": "CALL-O2", "lease_no": "LEAS-O"},
        ).json()
        assert second["credential"]["adopted_round"] == "LEAS-O#R2"
