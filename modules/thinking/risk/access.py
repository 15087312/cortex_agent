"""Risk 模式权限校验、层级边界与用户只读私聊查看凭证。

核心规则（docs/RISK_MODE_ARCHITECTURE.md §5.1 / §5.4 / §8.2）：
- 总指挥可按既有权限委派主管或专家。
- 主管仅可委派有权管理的专家，严禁主管创建/委派/接管/续跑/暂停/停止同级主管。
- 专家无委派权。
- 私聊线程仅双方成员与授权本地用户只读窗口可见；第三者（含非参与总指挥）拒绝枚举与读取。
- 只读查看凭证短期有效、严格绑定 (session_id, run_id, window_id)，且不能用于删除操作。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional

from modules.thinking.risk.contracts import MemberSpec


def can_delegate(
    actor: MemberSpec,
    target: MemberSpec,
    *,
    allow_expert_delegation: bool = True,
) -> tuple[bool, str]:
    """校验委派权限（禁止同级主管互派、禁止专家派活）。"""
    if actor.member_id == target.member_id:
        return False, "cannot_delegate_self"
    if actor.tier == "large":
        if target.tier in ("supervisor", "expert"):
            return True, "ok"
        return False, "invalid_target_tier"
    if actor.tier == "supervisor":
        if target.tier == "supervisor":
            return False, "peer_supervisor_delegation_forbidden"
        if target.tier != "expert":
            return False, "supervisor_can_only_delegate_expert"
        if not allow_expert_delegation:
            return False, "autonomous_expert_delegation_disabled"
        if not actor.can_delegate_experts:
            return False, "supervisor_lacks_delegation_permission"
        return True, "ok"
    return False, "expert_cannot_delegate"


def can_issue_assignment(actor: MemberSpec) -> bool:
    """只有总指挥能签发或扩展正式指派。"""
    return actor.tier == "large"


def can_review_round(actor: MemberSpec) -> bool:
    """只有总指挥可以评审轮次并决定是否继续。"""
    return actor.tier == "large"


@dataclass(frozen=True)
class _GrantRecord:
    token_hash: str
    session_id: str
    run_id: str
    expires_at: float
    window_id: str


class PrivateViewGrantStore:
    """管理用户独立私聊只读窗口的短期凭证（绑定 session_id + run_id + window_id）。"""

    def __init__(self, default_ttl_s: int = 900) -> None:
        self._default_ttl_s = max(60, int(default_ttl_s))
        self._grants: Dict[str, _GrantRecord] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(
        self,
        *,
        session_id: str,
        run_id: str,
        window_id: str = "default",
        ttl_s: Optional[int] = None,
    ) -> Dict[str, object]:
        wid = (window_id or "").strip() or "default"
        token = f"rvg_{secrets.token_urlsafe(32)}"
        ttl = max(60, min(int(ttl_s or self._default_ttl_s), 3600))
        rec = _GrantRecord(
            token_hash=self._hash(token),
            session_id=session_id,
            run_id=run_id,
            expires_at=time.time() + ttl,
            window_id=wid,
        )
        with self._lock:
            self._purge_locked()
            self._grants[rec.token_hash] = rec
        return {
            "view_token": token,
            "session_id": session_id,
            "run_id": run_id,
            "window_id": wid,
            "expires_in": ttl,
        }

    def verify(
        self,
        token: str,
        *,
        session_id: str,
        run_id: str,
        window_id: Optional[str] = None,
    ) -> bool:
        if not token or not token.startswith("rvg_"):
            return False
        th = self._hash(token)
        with self._lock:
            self._purge_locked()
            rec = self._grants.get(th)
            if rec is None:
                return False
            if not (
                hmac.compare_digest(rec.token_hash, th)
                and rec.session_id == session_id
                and rec.run_id == run_id
            ):
                return False
            if window_id is not None:
                expected_wid = (window_id or "").strip() or "default"
                if not hmac.compare_digest(rec.window_id, expected_wid):
                    return False
            return True

    def revoke_view(self, token: str, session_id: str, run_id: str, window_id: str) -> None:
        key = self._hash(token)
        with self._lock:
            rec = self._grants.get(key)
            if rec and (rec.session_id, rec.run_id, rec.window_id) == (session_id, run_id, window_id):
                del self._grants[key]

    def revoke_run(self, session_id: str, run_id: str) -> int:
        with self._lock:
            keys = [
                k for k, v in self._grants.items()
                if v.session_id == session_id and v.run_id == run_id
            ]
            for k in keys:
                self._grants.pop(k, None)
            return len(keys)

    def revoke_session(self, session_id: str) -> int:
        with self._lock:
            keys = [k for k, v in self._grants.items() if v.session_id == session_id]
            for k in keys:
                self._grants.pop(k, None)
            return len(keys)

    def _purge_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._grants.items() if v.expires_at <= now]
        for k in expired:
            self._grants.pop(k, None)


_grant_store: Optional[PrivateViewGrantStore] = None
_grant_store_lock = threading.Lock()


def get_private_view_grant_store() -> PrivateViewGrantStore:
    global _grant_store
    if _grant_store is None:
        with _grant_store_lock:
            if _grant_store is None:
                _grant_store = PrivateViewGrantStore()
    return _grant_store
