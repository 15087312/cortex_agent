"""Risk 模式 HTTP API 路由。

路由分层：
- config_router: GET/PUT /config/risk（必须在 /config/{key} 之前注册！）
- stream_risk_router: /stream/risk/*（公共运行历史、状态与黑板增量）
- risk_view_router: /risk-view/*（用户只读独立私聊窗口，短期凭证 + no-store + 隔离门禁）
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from modules.database.risk_private_repo import get_risk_private_repo
from modules.database.risk_repo import get_risk_repo
from modules.thinking.risk.access import (
    PrivateViewLimitError,
    get_private_view_grant_store,
)
from modules.thinking.risk.config_store import (
    ConfigVersionConflictError,
    get_risk_config_store,
)
from modules.thinking.risk.contracts import RiskSettingsModel

config_router = APIRouter(tags=["Risk配置"])
stream_risk_router = APIRouter(prefix="/stream/risk", tags=["Risk讨论"])
risk_view_router = APIRouter(prefix="/risk-view", tags=["Risk私聊只读"])


def is_private_isolation_ready() -> bool:
    """动态判定私聊隔离能力是否就绪（P5.5/P6.2 与系统级旁路隔离验收通过后默认开启）。

    未设置环境变量时默认返回 True；显式设为 0/false/no/off 时紧急关闭；非法取值按 fail-closed 关闭。
    """
    raw = os.environ.get("RISK_PRIVATE_ISOLATION_VERIFIED")
    if raw is None or not raw.strip():
        return True
    val = raw.strip().lower()
    if val in ("0", "false", "no", "off"):
        return False
    return val in ("1", "true", "yes", "on")


def _private_unavailable_response() -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "success": False,
            "error": {
                "code": "PRIVATE_ISOLATION_NOT_READY",
                "message": "私聊隔离环境已关闭或未就绪。",
            },
        },
        headers={"Cache-Control": "no-store"},
    )


def _is_loopback_host_header(raw_host: str) -> bool:
    """校验 HTTP Host 头严格指向本机回环（防 DNS Rebinding）。"""
    h = (raw_host or "").strip()
    if not h or any(ch.isspace() or ch in "/\\?#" for ch in h):
        return False
    try:
        parsed = urlsplit(f"http://{h}")
    except ValueError:
        return False
    return (
        parsed.username is None
        and parsed.hostname in ("127.0.0.1", "localhost", "::1")
        and parsed.path == ""
        and parsed.query == ""
        and parsed.fragment == ""
    )


def _check_local_user_request(request: Optional[Request]) -> Optional[JSONResponse]:
    """核验本机 Host、Origin 与非跨站浏览器请求（防 DNS Rebinding 与跨站访问私聊）。"""
    if request is None:
        return None
    from infra.local_session import local_origin

    host_hdr = (request.headers.get("host") or "").strip()
    if host_hdr:
        client_host = (request.client.host if request.client is not None else "") or ""
        is_testclient_default = host_hdr.lower() == "testserver" and client_host == "testclient"
        if not is_testclient_default and not _is_loopback_host_header(host_hdr):
            return JSONResponse(
                status_code=403,
                content={"success": False, "error": {"code": "FORBIDDEN", "message": "拒绝非本机 Host 访问私聊"}},
                headers={"Cache-Control": "no-store"},
            )
    origin = (request.headers.get("origin") or "").strip()
    if origin and not local_origin(origin):
        return JSONResponse(
            status_code=403,
            content={"success": False, "error": {"code": "FORBIDDEN", "message": "拒绝非本机来源访问私聊"}},
            headers={"Cache-Control": "no-store"},
        )
    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site == "cross-site":
        return JSONResponse(
            status_code=403,
            content={"success": False, "error": {"code": "FORBIDDEN", "message": "拒绝跨站请求"}},
            headers={"Cache-Control": "no-store"},
        )
    return None


class PutRiskConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: Optional[int] = None
    settings: Dict[str, Any]


@config_router.get("/config/risk")
async def get_risk_config():
    store = get_risk_config_store()
    version, cfg = store.get()
    priv_ok = is_private_isolation_ready()
    return {
        "success": True,
        "data": {
            "version": version,
            "settings": cfg.model_dump(mode="json"),
            "effective_limits": cfg.effective_limits(private_isolation_ok=priv_ok, deep_recall_ok=True),
            "estimate": cfg.estimate_calls(),
            "capabilities": {
                "risk_enabled": True,
                "private_isolation_ready": priv_ok,
                "deep_recall_isolated": True,
            },
        },
    }


@config_router.put("/config/risk")
async def put_risk_config(body: PutRiskConfigRequest):
    store = get_risk_config_store()
    try:
        validated = RiskSettingsModel.model_validate(body.settings)
    except ValidationError as exc:
        safe_errors = [
            {
                "loc": list(err.get("loc", ())),
                "msg": str(err.get("msg", "")),
                "type": str(err.get("type", "")),
            }
            for err in exc.errors(include_context=False)
        ]
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Risk 配置校验失败",
                    "details": safe_errors,
                },
            },
        )
    try:
        version, saved = store.save(validated, expected_version=body.expected_version)
    except ConfigVersionConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={"success": False, "error": {"code": "VERSION_CONFLICT", "message": str(exc)}},
        )
    priv_ok = is_private_isolation_ready()
    return {
        "success": True,
        "data": {
            "version": version,
            "settings": saved.model_dump(mode="json"),
            "effective_limits": saved.effective_limits(private_isolation_ok=priv_ok, deep_recall_ok=True),
            "estimate": saved.estimate_calls(),
            "capabilities": {
                "risk_enabled": True,
                "private_isolation_ready": priv_ok,
                "deep_recall_isolated": True,
            },
        },
    }


@stream_risk_router.get("/{session_id}/runs")
async def list_risk_runs(session_id: str, limit: int = Query(default=50, ge=1, le=200)):
    runs = get_risk_repo().list_runs(session_id, limit=limit)
    return {"success": True, "data": {"items": runs, "has_more": False, "next_cursor": None}}


@stream_risk_router.get("/{session_id}/runs/{run_id}")
async def get_risk_run_detail(session_id: str, run_id: str):
    repo = get_risk_repo()
    run = repo.get_run(run_id, session_id=session_id)
    if run is None:
        return JSONResponse(status_code=404, content={"success": False, "error": {"code": "NOT_FOUND", "message": "运行不存在"}})
    return {
        "success": True,
        "data": {
            "run": run,
            "members": repo.list_members(run_id),
            "rounds": repo.list_rounds(run_id),
            "latest_public_seq": repo.latest_public_seq(run_id),
        },
    }


@stream_risk_router.get("/{session_id}/runs/{run_id}/board")
async def get_risk_board(
    session_id: str,
    run_id: str,
    after_seq: int = Query(default=0, ge=0),
    before_seq: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
):
    repo = get_risk_repo()
    if repo.get_run(run_id, session_id=session_id) is None:
        return JSONResponse(status_code=404, content={"success": False, "error": {"code": "NOT_FOUND", "message": "运行不存在"}})
    if after_seq > 0 and before_seq is not None:
        return JSONResponse(
            status_code=422,
            content={"success": False, "error": {"code": "VALIDATION_ERROR", "message": "after_seq 与 before_seq 互斥"}},
        )
    page = repo.list_public_posts(run_id, after_seq=after_seq, before_seq=before_seq, limit=limit)
    return {"success": True, "data": page}


# ── 用户只读私聊独立窗口端点（no-store + 短期凭证 + window_id 绑定 + 隔离门禁） ──


@risk_view_router.post("/{session_id}/{run_id}/grant")
async def issue_private_view_grant(
    session_id: str,
    run_id: str,
    request: Request,
    x_risk_window_id: str = Header(default="default"),
):
    origin_err = _check_local_user_request(request)
    if origin_err is not None:
        return origin_err
    if not is_private_isolation_ready():
        return _private_unavailable_response()
    if get_risk_repo().get_run(run_id, session_id=session_id) is None:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": {"code": "NOT_FOUND", "message": "运行不存在"}},
            headers={"Cache-Control": "no-store"},
        )
    try:
        grant = get_private_view_grant_store().issue(
            session_id=session_id,
            run_id=run_id,
            window_id=x_risk_window_id,
        )
    except PrivateViewLimitError as exc:
        return JSONResponse(
            status_code=429,
            content={"success": False, "error": {"code": exc.code, "message": str(exc)}},
            headers={"Cache-Control": "no-store", "Retry-After": str(exc.retry_after_s)},
        )
    return JSONResponse(
        content={"success": True, "data": grant},
        headers={"Cache-Control": "no-store"},
    )


@risk_view_router.post("/{session_id}/{run_id}/revoke")
async def revoke_private_view_grant(
    session_id: str,
    run_id: str,
    request: Request,
    x_risk_view_token: str = Header(default=""),
    x_risk_window_id: str = Header(default="default"),
):
    denied = _check_local_user_request(request)
    if denied is not None:
        return denied
    # 关窗只撤销本窗口的凭证，门禁关闭后也允许清理。重复请求返回相同结果。
    get_private_view_grant_store().revoke_view(x_risk_view_token, session_id, run_id, x_risk_window_id)
    return JSONResponse(content={"success": True}, headers={"Cache-Control": "no-store"})


def _require_view_token(
    token: str,
    session_id: str,
    run_id: str,
    window_id: str,
) -> Optional[JSONResponse]:
    if not is_private_isolation_ready():
        return _private_unavailable_response()
    if not token:
        return JSONResponse(
            status_code=401,
            content={"success": False, "error": {"code": "UNAUTHORIZED", "message": "缺少私聊查看凭证"}},
            headers={"Cache-Control": "no-store"},
        )
    if not get_private_view_grant_store().verify(
        token, session_id=session_id, run_id=run_id, window_id=window_id
    ):
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": {"code": "NOT_FOUND", "message": "凭证无效或无权访问"}},
            headers={"Cache-Control": "no-store"},
        )
    return None


@risk_view_router.get("/{session_id}/{run_id}/threads")
async def list_private_threads_for_user(
    session_id: str,
    run_id: str,
    request: Request,
    x_risk_view_token: str = Header(default=""),
    x_risk_window_id: str = Header(default="default"),
):
    origin_err = _check_local_user_request(request)
    if origin_err is not None:
        return origin_err
    denied = _require_view_token(x_risk_view_token, session_id, run_id, x_risk_window_id)
    if denied is not None:
        return denied
    threads = get_risk_private_repo().list_threads_for_user(session_id, run_id)
    risk_repo = get_risk_repo()
    run_rec = risk_repo.get_run(run_id, session_id=session_id)
    members_list = risk_repo.list_members(run_id) if run_rec is not None else []
    member_names = {
        str(m["member_id"]): str(m.get("display_name") or m["member_id"])
        for m in members_list
        if m.get("member_id")
    }
    return JSONResponse(
        content={
            "success": True,
            "data": {
                "items": threads,
                "members": member_names,
                "run_status": str((run_rec or {}).get("state") or (run_rec or {}).get("status") or ""),
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@risk_view_router.get("/{session_id}/{run_id}/threads/{thread_id}/messages")
async def get_private_thread_messages_for_user(
    session_id: str,
    run_id: str,
    thread_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    x_risk_view_token: str = Header(default=""),
    x_risk_window_id: str = Header(default="default"),
):
    origin_err = _check_local_user_request(request)
    if origin_err is not None:
        return origin_err
    denied = _require_view_token(x_risk_view_token, session_id, run_id, x_risk_window_id)
    if denied is not None:
        return denied
    data = get_risk_private_repo().read_thread_for_user(
        session_id=session_id,
        run_id=run_id,
        thread_id=thread_id,
        after_seq=after_seq,
        limit=limit,
    )
    if data is None:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": {"code": "NOT_FOUND", "message": "线程不存在"}},
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        content={"success": True, "data": data},
        headers={"Cache-Control": "no-store"},
    )


@risk_view_router.delete("/{session_id}/{run_id}/threads/{thread_id}")
async def delete_private_thread_for_user(
    session_id: str,
    run_id: str,
    thread_id: str,
    request: Request,
    x_risk_view_token: str = Header(default=""),
    x_risk_delete_confirm: str = Header(default=""),
):
    origin_err = _check_local_user_request(request)
    if origin_err is not None:
        return origin_err
    # 只读凭证不能用于删除操作
    if x_risk_view_token:
        return JSONResponse(
            status_code=403,
            content={"success": False, "error": {"code": "FORBIDDEN", "message": "只读凭证不能执行删除"}},
            headers={"Cache-Control": "no-store"},
        )
    # 独立删除确认头，避免任意无头请求误删
    if x_risk_delete_confirm.strip().lower() != "confirmed":
        return JSONResponse(
            status_code=403,
            content={"success": False, "error": {"code": "DELETE_AUTH_REQUIRED", "message": "缺少独立删除授权确认"}},
            headers={"Cache-Control": "no-store"},
        )
    if get_risk_repo().get_run(run_id, session_id=session_id) is None:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": {"code": "NOT_FOUND", "message": "运行不存在"}},
            headers={"Cache-Control": "no-store"},
        )
    deleted = get_risk_private_repo().delete_thread(session_id, run_id, thread_id)
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": {"code": "NOT_FOUND", "message": "线程不存在"}},
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        content={"success": True, "data": {"deleted": thread_id}},
        headers={"Cache-Control": "no-store"},
    )
