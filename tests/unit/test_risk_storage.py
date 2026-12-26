"""Risk 公共仓库与独立私聊仓库测试（T04 / T05 / T12 / T17）。"""
from datetime import datetime, timedelta, timezone

import pytest

from modules.database.connection import DatabaseManager, config as db_config
from modules.database.risk_private_repo import (
    RiskPrivateAccessError,
    RiskPrivateRepository,
)
from modules.database.risk_repo import RiskRepository


def _make_temp_db(tmp_path, monkeypatch) -> DatabaseManager:
    db_file = tmp_path / "memory_test.db"
    monkeypatch.setattr(db_config, "sqlite_path", str(db_file))
    mgr = DatabaseManager()
    mgr.initialize()
    return mgr


class TestRiskRepository:
    def test_create_run_idempotent_and_finalize_once(self, tmp_path, monkeypatch):
        repo = RiskRepository(_make_temp_db(tmp_path, monkeypatch))
        r1, created1 = repo.create_run(
            session_id="ses_1",
            run_id="rrun_1",
            client_request_id="creq_1",
            target_rounds=4,
        )
        assert created1 is True
        r2, created2 = repo.create_run(
            session_id="ses_1",
            run_id="rrun_2",
            client_request_id="creq_1",
            target_rounds=4,
        )
        assert created2 is False
        assert r2["run_id"] == r1["run_id"]

        ok1 = repo.finalize_run_once(
            "rrun_1",
            terminal_state="completed",
            stop_reason="fixed_completed",
            final_response="最终答复",
            final_message_id="msg_final_1",
            completed_rounds=4,
            attempted_rounds=4,
        )
        assert ok1 is True
        # 终态不可二次覆盖
        ok2 = repo.finalize_run_once(
            "rrun_1",
            terminal_state="failed",
            stop_reason="timeout",
            final_response="覆盖答复",
            final_message_id="msg_final_2",
            completed_rounds=0,
            attempted_rounds=4,
        )
        assert ok2 is False
        fetched = repo.get_run("rrun_1")
        assert fetched is not None
        assert fetched["state"] == "completed"
        assert fetched["final_message_id"] == "msg_final_1"

    def test_public_board_seq_idempotency_and_pagination(self, tmp_path, monkeypatch):
        repo = RiskRepository(_make_temp_db(tmp_path, monkeypatch))
        repo.create_run(session_id="ses_1", run_id="rrun_b")
        p1, c1 = repo.append_public_post(
            run_id="rrun_b",
            round_no=1,
            sender_id="sup_a",
            sender_name="主管A",
            sender_tier="supervisor",
            kind="report",
            body="第一条公开报告",
            request_id="req_a1",
        )
        assert c1 is True and p1["public_seq"] == 1
        # 同 sender + request_id 幂等
        p1_dup, c1_dup = repo.append_public_post(
            run_id="rrun_b",
            round_no=1,
            sender_id="sup_a",
            sender_name="主管A",
            sender_tier="supervisor",
            kind="report",
            body="第一条公开报告",
            request_id="req_a1",
        )
        assert c1_dup is False and p1_dup["post_id"] == p1["post_id"]

        for i in range(2, 6):
            repo.append_public_post(
                run_id="rrun_b",
                round_no=1,
                sender_id="sup_b",
                sender_name="主管B",
                sender_tier="supervisor",
                kind="evidence",
                body=f"证据 {i}",
                request_id=f"req_b{i}",
            )
        page1 = repo.list_public_posts("rrun_b", after_seq=0, limit=3)
        assert [x["public_seq"] for x in page1["items"]] == [1, 2, 3]
        assert page1["has_more"] is True
        page2 = repo.list_public_posts("rrun_b", after_seq=page1["next_cursor"], limit=3)
        assert [x["public_seq"] for x in page2["items"]] == [4, 5]
        assert page2["has_more"] is False

    def test_autonomous_action_dedup_quota_and_depth(self, tmp_path, monkeypatch):
        repo = RiskRepository(_make_temp_db(tmp_path, monkeypatch))
        repo.create_run(session_id="ses_1", run_id="rrun_q")
        # 超过深度上限拒绝
        ok, reason, _ = repo.reserve_autonomous_action(
            run_id="rrun_q",
            action_id="act_d3",
            round_no=1,
            supervisor_id="sup_b",
            assignment_id="asg_1",
            scope_version=1,
            operation_key="op_d3",
            check_kind="null_check",
            max_per_supervisor=3,
            autonomy_depth=3,
            max_autonomy_depth=2,
        )
        assert ok is False and reason == "autonomy_depth_exceeded"

        for idx in range(1, 4):
            ok, reason, _ = repo.reserve_autonomous_action(
                run_id="rrun_q",
                action_id=f"act_{idx}",
                round_no=idx,
                supervisor_id="sup_b",
                assignment_id="asg_1",
                scope_version=1,
                operation_key=f"op_{idx}",
                check_kind="null_check",
                max_per_supervisor=3,
                autonomy_depth=1,
                max_autonomy_depth=2,
            )
            assert ok is True and reason == "reserved"

        # 相同 operation_key 跨轮去重
        ok_dup, reason_dup, _ = repo.reserve_autonomous_action(
            run_id="rrun_q",
            action_id="act_dup_op",
            round_no=4,
            supervisor_id="sup_b",
            assignment_id="asg_1",
            scope_version=1,
            operation_key="op_1",
            check_kind="null_check",
            max_per_supervisor=10,
            autonomy_depth=1,
            max_autonomy_depth=2,
        )
        assert ok_dup is False and reason_dup == "duplicate_operation"

        # 第四项超过个人配额 3 被拒
        ok_4, reason_4, _ = repo.reserve_autonomous_action(
            run_id="rrun_q",
            action_id="act_4",
            round_no=4,
            supervisor_id="sup_b",
            assignment_id="asg_1",
            scope_version=1,
            operation_key="op_4",
            check_kind="null_check",
            max_per_supervisor=3,
            autonomy_depth=1,
            max_autonomy_depth=2,
        )
        assert ok_4 is False and reason_4 == "supervisor_quota_exhausted"


class TestRiskPrivateRepository:
    def test_strict_pair_isolation_denies_third_party_and_commander(self, tmp_path):
        priv = RiskPrivateRepository(db_path=tmp_path / "private" / "risk_private.db")
        th_ab = priv.get_or_create_thread(
            session_id="ses_1",
            run_id="rrun_1",
            member_a="sup_b",
            member_b="sup_a",
            retention_days=7,
        )
        # 反向查找返回同一线程
        th_ba = priv.get_or_create_thread(
            session_id="ses_1",
            run_id="rrun_1",
            member_a="sup_a",
            member_b="sup_b",
            retention_days=7,
        )
        assert th_ab["thread_id"] == th_ba["thread_id"]
        assert th_ab["member_lo"] < th_ab["member_hi"]

        secret_marker = "PRIVATE_CANARY_98765"
        msg, created = priv.post_message(
            thread_id=th_ab["thread_id"],
            sender_id="sup_b",
            body=f"私聊线索：{secret_marker}",
            round_no=1,
            request_id="pm_1",
        )
        assert created is True

        # A 和 B 可见
        assert len(priv.list_threads_for_member("rrun_1", "sup_a")) == 1
        assert len(priv.list_threads_for_member("rrun_1", "sup_b")) == 1
        msgs_a = priv.read_messages_for_member(thread_id=th_ab["thread_id"], member_id="sup_a")
        assert secret_marker in msgs_a[0]["body"]

        # 第三者 C 和非参与总指挥都枚举不到、直读被拒
        for outsider in ("sup_c", "sup_b2", "orchestrator"):
            assert priv.list_threads_for_member("rrun_1", outsider) == []
            with pytest.raises(RiskPrivateAccessError):
                priv.read_messages_for_member(thread_id=th_ab["thread_id"], member_id=outsider)
            with pytest.raises(RiskPrivateAccessError):
                priv.post_message(
                    thread_id=th_ab["thread_id"],
                    sender_id=outsider,
                    body="越权注入",
                )

        # 决策记录：同一 message + recipient 唯一
        dec1, d_created1 = priv.record_decision(
            thread_id=th_ab["thread_id"],
            message_id=msg["message_id"],
            recipient_id="sup_a",
            decision="investigate",
        )
        dec2, d_created2 = priv.record_decision(
            thread_id=th_ab["thread_id"],
            message_id=msg["message_id"],
            recipient_id="sup_a",
            decision="decline",
        )
        assert d_created1 is True
        assert d_created2 is False
        assert dec1["decision_id"] == dec2["decision_id"]

    def test_expiry_purge_removes_all_records(self, tmp_path):
        priv = RiskPrivateRepository(db_path=tmp_path / "private" / "risk_private.db")
        th = priv.get_or_create_thread(
            session_id="ses_exp",
            run_id="rrun_exp",
            member_a="sup_a",
            member_b="sup_b",
            retention_days=1,
        )
        priv.post_message(thread_id=th["thread_id"], sender_id="sup_a", body="到期清理")
        future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=2)
        purged = priv.purge_expired(now=future)
        assert purged == 1
        assert priv.list_threads_for_user("ses_exp", "rrun_exp") == []

    def test_retention_zero_purged_on_run_finish(self, tmp_path):
        priv = RiskPrivateRepository(db_path=tmp_path / "private" / "risk_private.db")
        th = priv.get_or_create_thread(
            session_id="ses_r0",
            run_id="rrun_r0",
            member_a="sup_a",
            member_b="sup_b",
            retention_days=0,
        )
        assert th["expires_at"] is None
        priv.post_message(thread_id=th["thread_id"], sender_id="sup_a", body="运行结束清理")
        assert len(priv.list_threads_for_user("ses_r0", "rrun_r0")) == 1
        purged = priv.purge_run("ses_r0", "rrun_r0")
        assert purged == 1
        assert priv.list_threads_for_user("ses_r0", "rrun_r0") == []

    def test_retention_permanent_survives_expiry_while_custom_days_expire(self, tmp_path):
        priv = RiskPrivateRepository(db_path=tmp_path / "private" / "risk_private.db")
        th_perm = priv.get_or_create_thread(
            session_id="ses_perm",
            run_id="rrun_perm",
            member_a="sup_a",
            member_b="sup_b",
            retention_days=-1,
        )
        assert th_perm["expires_at"] is None
        priv.post_message(thread_id=th_perm["thread_id"], sender_id="sup_a", body="永久保留消息")

        th_custom = priv.get_or_create_thread(
            session_id="ses_custom",
            run_id="rrun_custom",
            member_a="sup_a",
            member_b="sup_b",
            retention_days=15,
        )
        assert th_custom["expires_at"] is not None
        priv.post_message(thread_id=th_custom["thread_id"], sender_id="sup_a", body="自定义15天消息")

        # 16 天后清理：自定义 15 天应被清理，永久保留仍存在
        future_16d = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=16)
        assert priv.purge_expired(now=future_16d) == 1
        assert priv.list_threads_for_user("ses_custom", "rrun_custom") == []
        assert len(priv.list_threads_for_user("ses_perm", "rrun_perm")) == 1

        # 10 年后清理：永久保留仍必须存活且可读
        future_10y = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=3650)
        assert priv.purge_expired(now=future_10y) == 0
        msgs = priv.read_messages_for_member(thread_id=th_perm["thread_id"], member_id="sup_a")
        assert len(msgs) == 1 and msgs[0]["body"] == "永久保留消息"
