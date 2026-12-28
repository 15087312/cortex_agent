"""
流式思考 API — WebSocket + SSE

能力：
- 统一事件 envelope（WS/SSE 同构）
- 会话创建与上下文查询
- 接入真实调度链（UnifiedScheduler）
- 自动记忆提取与个性化注入
"""
import asyncio
import json
import threading
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional
from sqlalchemy.exc import SQLAlchemyError
from datetime import datetime

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect

from infra.errors import AppError, ErrorCode
from sse_starlette.sse import EventSourceResponse

# MultiModelOrchestrator 不在顶层导入：multi_model_orchestrator 会在运行期回调本模块
# （mental 事件推送，见其 :588 的 `from modules.thinking.api_stream import ...`）。
# 两条边若都在模块级，就构成模块级循环依赖，导入顺序稍有变化即
# `ImportError: cannot import name 'MultiModelOrchestrator' from partially initialized module`。
# 该反向边本就是惰性的，此处同样惰性化后，本组环只剩函数内边，导入顺序不再敏感。
# 非对话 role 由公共层统一定义（agent / chatonly 共用），避免两份定义漂移
from modules.thinking.context.dialog_memory import NON_DIALOG_ROLES as _NON_DIALOG_ROLES
from utils.logger import setup_logger

router = APIRouter(prefix="/stream", tags=["流式思考"])
logger = setup_logger("stream_api")


from modules.thinking.connection_manager import ConnectionManager  # noqa: E402, F401


connection_manager = ConnectionManager()


_WS_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def _ws_header(websocket: WebSocket, name: str) -> str:
    """大小写无关读取 WebSocket 请求头（兼容 Starlette Headers 与测试用 dict）。"""
    headers = getattr(websocket, "headers", None)
    if not headers:
        return ""
    val = headers.get(name)
    if val is None and hasattr(headers, "items"):
        target = name.lower()
        for k, v in headers.items():
            if str(k).lower() == target:
                val = v
                break
    return val.strip() if isinstance(val, str) else ""


def _ws_is_loopback(websocket: WebSocket) -> bool:
    """判断 WebSocket 是否来自本机回环（与 api/main.py:_is_loopback_client 对齐，校验 X-Forwarded-For 全跳）。"""
    xff = _ws_header(websocket, "x-forwarded-for")
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if any(h not in _WS_LOOPBACK_HOSTS for h in hops):
            return False
    client = getattr(websocket, "client", None)
    host = getattr(client, "host", "")
    host = host.strip() if isinstance(host, str) else ""
    return host in _WS_LOOPBACK_HOSTS


def _ws_is_cross_site(websocket: WebSocket) -> bool:
    """拦截跨站浏览器 WebSocket 握手（CSWSH 防护）；允许无 Origin 的非浏览器客户端（CLI / Qt）。"""
    from infra.local_session import local_origin

    fetch_site = _ws_header(websocket, "sec-fetch-site").lower()
    if fetch_site == "cross-site":
        return True
    origin = _ws_header(websocket, "origin")
    if origin and not local_origin(origin):
        return True
    return False


# @link:block FnModulesThinkingApiStreamWsAuthOk_e49337 = Structure
def _ws_auth_ok(websocket: WebSocket) -> bool:
    """WebSocket 握手鉴权（与 HTTP 中间件 api_key_middleware 行为一致）。

    - 强制拦截跨站浏览器来源（Origin 非本机或 Sec-Fetch-Site: cross-site），防 CSWSH
    - SIMPLE_API_KEY 未配置时：仅本机回环且未开启 AUTH_FAIL_CLOSED 放行，远程来源 fail-closed 拒绝
    - 已配置时：校验 X-API-Key header / ?api_key=（仅 ASCII 走 hmac 常量时间比较）、
      本机回环 ui 会话令牌或本机受信任代理凭据 X-Cortex-Bridge

    浏览器原生 WebSocket 无法设置自定义 header，故前端走 query 参数；
    CLI（aiohttp）带 X-API-Key header。
    """
    try:
        from config.settings import settings as _cfg
        expected = getattr(_cfg, "SIMPLE_API_KEY", "") or ""
        fail_closed = bool(getattr(_cfg, "AUTH_FAIL_CLOSED", False))
    except Exception as e:
        # 配置读取异常绝不能等价于"没配 key"→ 否则整条 WS 链路变成免鉴权。
        logger.warning(f"[ws_auth] 读取 SIMPLE_API_KEY 失败，拒绝握手: {e}", exc_info=True)
        return False

    if _ws_is_cross_site(websocket):
        logger.warning("[ws_auth] 拒绝跨站 WebSocket 握手 (Origin=%s)", _ws_header(websocket, "origin"))
        return False

    is_loopback = _ws_is_loopback(websocket)

    if not expected:
        if fail_closed or not is_loopback:
            logger.warning(
                "[ws_auth] 未配置 API Key 且拒绝非受信任来源握手 (fail-closed): host=%s",
                getattr(getattr(websocket, "client", None), "host", ""),
            )
            return False
        return True

    import hmac
    header_key = _ws_header(websocket, "x-api-key")
    qparams = getattr(websocket, "query_params", None)
    raw_query_key = qparams.get("api_key") if qparams else ""
    query_key = raw_query_key if isinstance(raw_query_key, str) else ""

    if expected.isascii():
        if header_key and header_key.isascii() and hmac.compare_digest(header_key, expected):
            return True
        if query_key and query_key.isascii() and hmac.compare_digest(query_key, expected):
            return True

    from infra.local_session import trusted_proxy, valid
    if is_loopback and valid(header_key or query_key, "ui", expected):
        return True
    bridge = _ws_header(websocket, "x-cortex-bridge")
    if is_loopback and bridge and trusted_proxy({"x-cortex-bridge": bridge}):
        return True
    return False


# ── model_id 到显示名称的解析缓存 ──
_identity_name_cache: Dict[str, str] = {}

# @link:block FnModulesThinkingApiStreamResolveIdentityName_cc62b4 = Structure
def _resolve_identity_name(model_id: str) -> str:
    """从 model_id（如 supervisor_code_001）解析显示名称（如 代码主管）"""
    import re
    if not model_id:
        return ""
    if model_id in _identity_name_cache:
        return _identity_name_cache[model_id]

    # 去除尾部 _number（如 _001、_002）
    base = re.sub(r'_\d+$', '', model_id)

    try:
        from modules.thinking.identity import get_identities
        identities = get_identities()
        # 先尝试直接用 key 查（model_id 即 key 或 base 即 key 的情况）
        identity = identities.get(base)
        if identity:
            name = identity.get("name", "")
            if name:
                _identity_name_cache[model_id] = name
                return name
        # 反向匹配：身份模板的 model_id 字段去掉尾部编号后与 base 相等
        # （roles.yaml 中 key=code_supervisor，但 model_id=supervisor_code_001）
        for key, ident in identities.items():
            tmid = ident.get("model_id", "")
            if not tmid:
                continue
            tbase = re.sub(r'_\d+$', '', tmid)
            if tbase == base:
                name = ident.get("name", "")
                _identity_name_cache[model_id] = name
                return name
    except Exception as e:
        logger.debug("获取模型身份名称失败: %s", e)
    _identity_name_cache[model_id] = ""
    return ""


# @link:block FnModulesThinkingApiStreamResolveActiveIdentityName_872cb9 = Structure
def _resolve_active_identity_name() -> str:
    """当前激活的大模型显示名（如「无道德逆向专家」）。

    切换人设后必须按「发言当时」的显示名落库，否则历史恢复会统一回退成
    「总指挥」。自定义 large agent 的 name 在 personas.yaml 的 custom_agents 里。
    """
    try:
        from modules.thinking.multi_model_orchestrator import resolve_active_large_role
        role = resolve_active_large_role()
    except Exception:
        role = ""
    name = _resolve_identity_name(role) if role else ""
    if name:
        return name
    try:
        from config.settings import settings as _cfg
        agent = _cfg.get_custom_agent(role) if role else None
        if agent and agent.get("name"):
            return str(agent["name"])
    except (ImportError, AttributeError, KeyError) as _exc:
        logger.debug("[_resolve_active_identity_name] 查询自定义角色名失败，回退默认: %s", _exc)
    return _resolve_identity_name("large_primary") or "总指挥"


# ── 事件缓冲区（进程内，供断线重连补发瞬态事件） ──
# 持久事件另写 session_events 表（Phase 1）；缓冲只解决“同一个连接断一下”的补发，
# 刷新/重开会话由事件表重建。seq 统一由 SessionEventRepository 分配。
import collections as _collections
_event_buffers: Dict[str, _collections.deque] = {}  # session_id → deque(maxlen=200)
_event_seq: Dict[str, int] = {}  # session_id → 单调递增序号（仓储不可用时的兜底）
# @link:block FnModulesThinkingApiStreamRecordEvent_9796ea = Structure
def _record_event(session_id: str, envelope: Dict[str, Any]) -> int:
    """分配 seq（并落库持久事件），再进环形缓冲。返回 seq。

    任何异常都不能阻断实时推送：落库失败时退回进程内计数，前端仍能实时看到。
    """
    seq = None
    try:
        from modules.database.session_events import get_session_event_repo
        repo = get_session_event_repo()
        # 首次分配或重启后仓储可能落后于已实时推送的帧，复用序号会使重连客户端跳过新结果。
        last_seq = _event_seq.get(session_id, 0)
        if last_seq and hasattr(repo, "observe_seq"):
            repo.observe_seq(session_id, last_seq)
        seq = repo.append_envelope(session_id, envelope)
    except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
        logger.warning("[EventLog] 事件仓储不可用，使用进程内序号 (%s)", type(e).__name__)
    if seq is None:
        seq = _event_seq.get(session_id, 0) + 1
        envelope.pop("_replay_seq", None)
        envelope["_seq"] = seq
    _event_seq[session_id] = max(_event_seq.get(session_id, 0), int(seq))
    buf = _event_buffers.get(session_id)
    if buf is None:
        buf = _collections.deque(maxlen=200)
        _event_buffers[session_id] = buf
    buf.append(envelope)
    return int(seq)


# @link:block FnModulesThinkingApiStreamResolveContextWindow_7fd405 = Structure
def _resolve_context_window(tier: str = "large") -> int:
    """按模型层级解析输入上下文窗口大小（token 数）— 不硬编码，取自配置。

    与 model_runner.context_window_size 同源：settings.get_context_length(tier)
    （LARGE/MEDIUM/SMALL_MODEL_CONTEXT_LENGTH → CONTEXT_WINDOW_SIZE）。
    配置缺失时返回 0（前端据此隐藏上下文条，而非显示一个编造的窗口值）。
    """
    try:
        from config.settings import settings as _cfg
        return int(_cfg.get_context_length(tier) or 0)
    except Exception:
        return 0


# @link:block FnModulesThinkingApiStreamBuildEvent_1ead87 = Structure
def _build_event(
        *,
        session_id: str,
        msg_type: str,
        event: str,
        content: str = "",
        role: str = "system",
        data: Optional[Dict[str, Any]] = None,
        require_ack: bool = False,
) -> Dict[str, Any]:
    """统一事件 envelope（WS/SSE 同构）"""
    envelope = {
        "type": msg_type,
        "event": event,
        "session_id": session_id,
        "role": role,
        "content": content,
        "data": data or {},
        "timestamp": time.time(),
    }
    if require_ack:
        envelope["require_ack"] = True
        envelope["ack_id"] = f"ack_{session_id[:8]}_{uuid.uuid4().hex[:8]}"
    return envelope


from modules.thinking.stream_thinking_system import StreamThinkingSystem  # noqa: E402, F401


_thinking_system: Optional[StreamThinkingSystem] = None
_thinking_system_lock = threading.Lock()

# 主事件循环引用（lifespan 启动时记录）：供后台线程（如主动搭话）跨线程提交协程，
# 避免在无活跃 WS 连接时 connection_manager._loop 为 None 导致持久化走错路径
_main_event_loop: Optional[asyncio.AbstractEventLoop] = None


# @link:block FnModulesThinkingApiStreamGetThinkingSystem_edf593 = Structure
def get_thinking_system() -> StreamThinkingSystem:
    """端口优先取流式思考系统：接管 ``thinking_system`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_thinking_system`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("thinking_system")
    if factory is None:
        return _default_thinking_system()
    return factory()


# @link:block FnModulesThinkingApiStreamDefaultThinkingSystem_774af5 = Structure
def _default_thinking_system() -> StreamThinkingSystem:
    global _thinking_system
    if _thinking_system is None:
        with _thinking_system_lock:
            if _thinking_system is None:
                _thinking_system = StreamThinkingSystem()
    return _thinking_system


# @link:block FnModulesThinkingApiStreamInitializeSystem_0e338d = Structure
async def initialize_system():
    """初始化流式思考系统"""
    # 记录主事件循环，供后台线程（主动搭话等）跨线程安全提交协程
    global _main_event_loop
    try:
        _main_event_loop = asyncio.get_running_loop()
    except (RuntimeError,) as _swallowed_err:
        logger.debug(f"[initialize_system] ignored Exception: {_swallowed_err}")
    return get_thinking_system()


# @link:block FnModulesThinkingApiStreamAckEndpoint_2a0e7f = Structure
@router.post("/ack")
async def acknowledge_frame(body: dict = None):
    """SSE 客户端回执端点（SSE 单向，无法走 WS 回执）。

    前端收到 require_ack 帧后 POST {session_id, ack_id}，后端兑现对应 Future。
    """
    data = body or {}
    ack_id = str(data.get("ack_id") or "")
    ok = connection_manager.resolve_ack(ack_id) if ack_id else False
    return {"success": True, "data": {"resolved": ok}}


# @link:block FnModulesThinkingApiStreamCreateSession_a908a8 = Structure
@router.post("/session")
async def create_session():
    """创建流式会话"""
    system = get_thinking_system()
    session_id = await system.create_session()
    return {"success": True, "data": {"session_id": session_id}}


# @link:block FnModulesThinkingApiStreamSafeThink_6504b4 = Structure
async def _safe_think(
    system,
    session_id: str,
    user_input: str,
    callback=None,
    mode: Optional[str] = None,
    client_request_id: str = "",
    authored_text: Optional[str] = None,
    web_search: bool = False,
) -> None:
    """包一层 think 调用：调度抛异常时也保存一条错误回复，保证会话历史有记录。

    think 任务通过 asyncio.create_task 独立于 WebSocket/SSE 连接运行，
    连接断开不影响处理；此处兜底异常，避免"思考失败但会话无任何记录"。
    """
    try:
        think_kwargs: Dict[str, Any] = {"callback": callback}
        if mode:
            think_kwargs["mode"] = mode
        if client_request_id:
            think_kwargs["client_request_id"] = client_request_id
        if authored_text is not None:
            think_kwargs["authored_text"] = authored_text
        if web_search:
            think_kwargs["prepare_search"] = _augment_agent_web_search
        await system.think(session_id, user_input, **think_kwargs)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"[think] 调度失败: {e}")
        error_text = f"[模型调用失败: {e}]"
        try:
            await system._append_message(
                session_id, "assistant", error_text,
                identity_name=_resolve_active_identity_name(),
            )
        except (SQLAlchemyError, OSError, RuntimeError) as _swallowed_err:
            logger.debug(f"[_safe_think] ignored Exception: {_swallowed_err}")
        try:
            await system._emit(
                session_id,
                _build_event(
                    session_id=session_id,
                    msg_type="error",
                    event="think_error",
                    content=error_text,
                    role="system",
                ),
                callback,
            )
        except Exception as _swallowed_err:
            logger.debug(f"[_safe_think] ignored Exception: {_swallowed_err}")


# @link:block FnModulesThinkingApiStreamCleanupSessionOnDisconnect_3ae28e = Structure
def _cleanup_session_on_disconnect(session_id: str, tag: str = "WS") -> None:
    """客户端断开后的会话清理（WebSocket / SSE 共用）。

    前端断开 → 自动拒绝该会话所有待审批（工具审批/模式切换）与待交互
    （ask_user_intent）：防止审批 future 永久挂起 + Suspension 全局计时冻结。
    """
    try:
        from infra.security_gate import get_tool_security_gate_cls as _get_gate_cls
        ToolSecurityGate = _get_gate_cls()
        ToolSecurityGate.reject_session_reviews(session_id)
    except Exception as e:
        logger.warning(f"[{tag}] 清理待审批失败，审批 Future 可能永久挂起 session={session_id}: {e}", exc_info=True)
    try:
        from modules.thinking.core.model_runner import reject_session_user_responses
        reject_session_user_responses(session_id)
    except Exception as e:
        logger.warning(f"[{tag}] 清理待交互失败，提问 Future 可能永久挂起 session={session_id}: {e}", exc_info=True)
    try:
        from modules.thinking import pending_requests as _pending
        _pending.clear(session_id)
    except Exception as e:
        logger.warning(f"[{tag}] 清理待办卡片失败，旧卡片可能残留 session={session_id}: {e}", exc_info=True)


# @link:block FnModulesThinkingApiStreamAugmentAgentWebSearch_d15022 = Structure
async def _augment_agent_web_search(session_id: str, query: str) -> None:
    """Agent 模式：用户开启联网搜索时，把结果作为本轮临时 system 上下文注入。

    不写入用户消息/会话历史，只影响本轮 prompt；回合结束后清理。
    """
    try:
        from infra.tool_manager.tools import web_search as _ws_tool
        res = await _ws_tool.web_search(query, limit=5, fetch_content=False)
        results = res.get("results") or []
        if results:
            lines = []
            for i, r in enumerate(results[:5], 1):
                lines.append(
                    f"[{i}] {r.get('title', '')}\n    {r.get('snippet', '')}\n    {r.get('url', '')}"
                )
            text = (
                "【联网搜索结果】（用户本轮开启了联网搜索，请优先据此回答并标注来源）\n"
                + "\n".join(lines)
            )
            notice = f"【联网搜索】{query} → 找到 {len(results)} 条结果"
        else:
            text = "【联网搜索】用户本轮开启了联网搜索，但未找到相关结果。"
            notice = f"【联网搜索】{query} → 未找到结果"
        from modules.thinking.core.model_runner import _session_extra_context
        _session_extra_context[session_id] = text
        await connection_manager.send_json(
            session_id,
            _build_event(
                session_id=session_id,
                msg_type="thinking",
                event="thinking_step",
                content=notice,
                role="thinking",
                data={"tier": "large", "source": "web_search"},
            ),
        )
    except Exception as e:
        logger.debug(f"[web_search] Agent 联网搜索失败（忽略）: {e}")


# @link:block FnModulesThinkingApiStreamWebsocketChat_8f8309 = Structure
@router.websocket("/ws/{session_id}")
async def websocket_chat(websocket: WebSocket, session_id: str, mode: Optional[str] = None):
    """
    WebSocket 实时聊天

    客户端发送：{"type":"input","content":"..."}
    服务端返回：统一 envelope

    鉴权：与 HTTP 中间件一致（X-API-Key header 或 ?api_key= 查询参数，
    未配置 SIMPLE_API_KEY 的开发模式放行）。
    """
    if not _ws_auth_ok(websocket):
        await websocket.close(code=4401, reason="未授权访问：缺少或无效的 API Key")
        return
    await connection_manager.connect(session_id, websocket)

    system = get_thinking_system()
    await system.start(session_id)

    is_processing = bool((getattr(system, "sessions", {}).get(session_id) or {}).get("processing", False))
    await connection_manager.send_json(
        session_id,
        _build_event(
            session_id=session_id,
            msg_type="ack",
            event="session_ready",
            content="WebSocket 会话已建立",
            role="system",
            data={"processing": is_processing},
        ),
    )

    # Phase 4：补发已持久化的投影（todos/runners/tokenUsage/contextPressure），
    # 重连（页面未刷新）时也能立刻拿到当前状态，不必等下一次状态变化。
    try:
        from modules.thinking import projections
        projections.push_current(session_id)
    except Exception as e:
        logger.debug(f"[Projection] 补发投影失败 (非致命): {e}")

    # Phase 4.b：待审批/待回答请求也补发一次——刷新后用快照重建横幅，用户才能继续作答
    try:
        from modules.thinking import pending_requests
        pending_requests.broadcast(session_id)
    except Exception as e:
        logger.debug(f"[Pending] 补发待办快照失败 (非致命): {e}")

    try:
        while True:
            data = await websocket.receive_text()

            try:
                msg_data = json.loads(data)
            except json.JSONDecodeError:
                msg_data = {"type": "input", "content": data}
            if not isinstance(msg_data, dict):
                msg_data = {"type": "input", "content": data}

            msg_type = msg_data.get("type", "input")

            if msg_type in ("ack", "ack_response"):
                # 前端对 require_ack 帧的回执：不作为用户输入，仅兑现等待中的 Future
                ack_id = str(msg_data.get("ack_id") or "")
                if ack_id:
                    connection_manager.resolve_ack(ack_id)
                continue

            if msg_type == "input":
                user_content = msg_data.get("content", "")
                attachments = msg_data.get("attachments") or []
                authored_text = (user_content or "") if attachments else None
                if user_content or attachments:
                    # 附件（图片→视觉描述 / 文件→内容）注入上下文
                    if attachments:
                        from modules.thinking.attachment_handler import validate_attachments
                        att_err = validate_attachments(attachments)
                        if att_err:
                            await connection_manager.send_json(
                                session_id,
                                _build_event(
                                    session_id=session_id,
                                    msg_type="error",
                                    event="attachment_error",
                                    content=f"附件格式错误: {att_err}",
                                    role="system",
                                ),
                            )
                            continue
                        try:
                            from modules.thinking.attachment_handler import (
                                parse_attachments, extract_images, summarize_attachments,
                                is_image_attachment, is_image_enabled_for_tier,
                            )
                            from config.settings import settings
                            # 同 API 自动按标准多模态直连；否则按 CHAT_IMAGE_MODE 决定
                            image_mode = str(getattr(settings, "CHAT_IMAGE_MODE", "describe") or "describe").lower()
                            enable_image = is_image_enabled_for_tier("large")
                            same_vision_api = settings.vision_matches_text_api("large")
                            raw_images = extract_images(attachments)
                            shared_img_desc = ""
                            if enable_image and (same_vision_api or image_mode == "direct"):
                                att_images = raw_images
                                att_text = await summarize_attachments(attachments)
                            elif not enable_image:
                                # 大模型关闭原生图片直连时，跳过图片处理，只保留非图片附件
                                att_images = []
                                non_img_atts = [a for a in attachments if not is_image_attachment(a)]
                                att_text = await summarize_attachments(non_img_atts) if non_img_atts else ""
                            else:
                                att_images = []
                                att_text = await parse_attachments(attachments)
                                shared_img_desc = att_text if raw_images else ""
                            if att_text:
                                user_content = (user_content + "\n\n" + att_text) if user_content else att_text
                        except Exception as e:
                            logger.warning(f"附件解析失败: {e}")
                            att_images = []
                            raw_images = []
                            shared_img_desc = ""
                    else:
                        att_images = []
                        raw_images = []
                        shared_img_desc = ""
                    # 执行模式禁止经 WS 注入（无鉴权旁路会绕过 PUT /config 的认证）。
                    # 模式切换必须走 PUT /config/EXECUTION_MODE（CLI 的 _set_execution_mode 已按此实现）。

                    # 当前回合图片（直连多模态 + 跨层委派透传）：
                    # 1. contextvar 给本轮大模型；2. 会话回合缓存供被委托的主管/专家按各自层开关消费
                    from modules.thinking.turn_images import (
                        set_turn_images, set_session_turn_images, clear_session_turn_images,
                    )
                    set_turn_images(att_images or None)
                    if raw_images or shared_img_desc:
                        set_session_turn_images(session_id, raw_images, description=shared_img_desc)
                    else:
                        clear_session_turn_images(session_id)


# @link:block FnModulesThinkingApiStreamRunTurn_b79704 = Structure
                    _req_id = str(msg_data.get("client_request_id") or "")
                    _turn_mode = mode

                    async def _run_turn(user_content=user_content, _turn_mode=_turn_mode, _req_id=_req_id,
                                        authored_text=authored_text, web_search=bool(msg_data.get("web_search"))):
                        try:
                            await _safe_think(
                                system,
                                session_id,
                                user_content,
                                mode=_turn_mode,
                                client_request_id=_req_id, authored_text=authored_text, web_search=web_search,
                            )
                        finally:
                            try:
                                clear_session_turn_images(session_id)
                            except (KeyError, RuntimeError) as _exc:
                                logger.warning("[_run_turn] 清理会话临时图片失败: %s", _exc)
                            try:
                                from modules.thinking.core.model_runner import _session_extra_context
                                _session_extra_context.pop(session_id, None)
                            except (ImportError, KeyError, AttributeError) as _exc:
                                logger.debug("[_run_turn] 清理 _session_extra_context 跳过: %s", _exc)

                    asyncio.create_task(_run_turn())

            elif msg_type == "stop":
                _stop_run_id = str(msg_data.get("run_id") or "")
                if _stop_run_id:
                    if not await system.stop(session_id, run_id=_stop_run_id):
                        await connection_manager.send_json(session_id, _build_event(
                            session_id=session_id, msg_type="ack", event="stop_ignored",
                            content="已忽略过期的 Risk 停止请求", role="system",
                            data={"run_id": _stop_run_id},
                        ))
                        continue
                else:
                    await system.stop(session_id)
                await connection_manager.send_json(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="done",
                        event="stopped",
                        content="会话已停止",
                        role="system",
                    ),
                )
                # 不 break — 保持 WebSocket 连接，允许后续发送新消息

            elif msg_type == "sync":
                # 断线/刷新后增量补偿：前端发送 last_seq，服务端分页拉全缺失事件，避免超过单页上限时出现空洞。
                try:
                    last_seq = int(msg_data.get("last_seq", 0) or 0)
                except (TypeError, ValueError):
                    last_seq = 0
                merged: Dict[int, Dict[str, Any]] = {}
                _page_size = 1000
                _max_pages = 100
                _truncated = False
                _cursor = last_seq
                try:
                    from modules.database.session_events import get_session_event_repo
                    _repo = get_session_event_repo()
                    for _ in range(_max_pages):
                        page = _repo.list_events(
                            session_id, after_seq=_cursor, limit=_page_size
                        )
                        if not page:
                            break
                        for ev in page:
                            ev_seq = int(ev.get("_seq", 0) or 0)
                            merged[ev_seq] = ev
                            if ev_seq > _cursor:
                                _cursor = ev_seq
                        if len(page) < _page_size:
                            break
                    else:
                        _truncated = True
                except Exception as e:
                    logger.debug(f"[EventLog] 读取待补发事件失败 (非致命): {e}")
                buf = _event_buffers.get(session_id)
                if buf:
                    for ev in buf:
                        seq = int(ev.get("_seq", 0) or 0)
                        # 持久事件只从仓储分页返回。缓冲帧不能把游标推进到尚未读取的事件之后。
                        if seq > last_seq and not ev.get("_replay_seq"):
                            merged.setdefault(seq, ev)
                missed = [merged[k] for k in sorted(merged) if k > last_seq]
                for ev in missed:
                    await connection_manager.send_json(session_id, ev)
                await connection_manager.send_json(
                    session_id,
                    _build_event(
                        session_id=session_id, msg_type="ack",
                        event="sync_complete",
                        content=f"已补发 {len(missed)} 条事件",
                        role="system",
                        data={
                            "last_seq": _cursor,
                            "truncated": _truncated,
                        },
                    ),
                )

            elif msg_type == "ping":
                await connection_manager.send_json(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="ack",
                        event="pong",
                        content="pong",
                        role="system",
                    ),
                )

            elif msg_type == "security_response":
                request_id = msg_data.get("request_id", "")
                approved = msg_data.get("approved", False)
                reason = msg_data.get("reason", "")
                scope = str(msg_data.get("scope") or "once").strip() or "once"
                if request_id:
                    try:
                        from infra.security_gate import get_tool_security_gate_cls as _get_gate_cls
                        ToolSecurityGate = _get_gate_cls()
                        ToolSecurityGate.resolve_review(
                            request_id, approved, reason, session_id=session_id, scope=scope
                        )
                    except TypeError:
                        # 兼容旧版测试桩（仅接收 4 参数）
                        ToolSecurityGate.resolve_review(request_id, approved, reason, session_id=session_id)
                    except Exception as e:
                        logger.warning(f"[安全审查] 响应处理失败: {e}")
                    try:
                        from modules.thinking import pending_requests as _pending
                        _pending.resolve_and_broadcast(
                            session_id, request_id, {"approved": bool(approved)}
                        )
                    except Exception as e:
                        logger.debug(f"[Pending] 结束审批失败 (非致命): {e}")

            elif msg_type == "interactive_response":
                request_id = msg_data.get("request_id", "")
                if request_id:
                    try:
                        from modules.thinking.core.model_runner import _runner_managers, _runner_managers_lock
                        resolved = False
                        with _runner_managers_lock:
                            # 只在发起请求的会话内查找：防止别的会话凭 request_id 处理本会话提问
                            mgr = _runner_managers.get(session_id)
                        if mgr is not None:
                            response_data = {k: v for k, v in msg_data.items() if k != "type"}
                            if mgr.resolve_user_response(request_id, response_data):
                                resolved = True
                                logger.info(f"[交互响应] request_id={request_id} 已路由")
                        if not resolved:
                            logger.warning(f"[交互响应] 未找到等待中的 request_id={request_id}")
                    except Exception as e:
                        logger.warning(f"[交互响应] 处理失败: {e}", exc_info=True)
                    # Phase 4.b：不论 Future 是否找到，都从待办表移除（避免前端留下死按钮）
                    try:
                        from modules.thinking import pending_requests as _pending
                        _pending.resolve_and_broadcast(
                            session_id, request_id,
                            {"answer": str(msg_data.get("answer", ""))},
                        )
                    except Exception as e:
                        logger.debug(f"[Pending] 结束提问失败 (非致命): {e}")
            else:
                await connection_manager.send_json(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="error",
                        event="unsupported_type",
                        content=f"不支持的消息类型: {msg_type}",
                        role="system",
                    ),
                )

    except WebSocketDisconnect:
        logger.info(f"WebSocket 断开: {session_id}")
    finally:
        was_current = await connection_manager.disconnect(session_id, websocket)
        # 只有「当前出口真的断了、且没有其它出口」才能清理待审批/待提问；
        # 会话接管时旧连接的 finally 不得误杀新连接的交互请求。
        if was_current and not connection_manager.has_active_export(session_id):
            _cleanup_session_on_disconnect(session_id)


def _iter_committed_events(repo, session_id: str, after_seq: int, through: Optional[int] = None):
    """按提交序分页。实时通知可乱序，只用它触发读取已提交的前缀。"""
    page_size = 500
    for _ in range(100):
        events = repo.list_events(session_id, after_seq=after_seq, limit=page_size)
        for event in events:
            after_seq = int(event["_seq"])
            if through is not None and after_seq > through:
                return
            yield event
        if len(events) < page_size:
            return


def _sse_event(event: Dict[str, Any], replay_seq: Optional[int] = None) -> Dict[str, Any]:
    frame = {
        "event": event.get("event", event.get("type", "message")),
        "data": json.dumps(event, ensure_ascii=False),
    }
    if replay_seq is not None:
        frame["id"] = str(replay_seq)
    return frame


# @link:block FnModulesThinkingApiStreamStreamSse_1163ca = Structure
async def _stream_sse(
    session_id: str,
    question: str = "",
    *,
    last_event_id: Optional[str] = None,
    request: Any = None,
    mode: Optional[str] = None,
    client_request_id: str = "",
):
    # 0) 若为持续流式订阅（含 question），必须先订阅再查 DB 补发，消除“补发与订阅之间”漏帧竞态。
    stream_queue: Optional[asyncio.Queue] = None
    replayed_max_seq = 0
    initial_cursor = 0
    if question:
        stream_queue = connection_manager.subscribe_stream(session_id)

    try:
        # 1) SSE 断点续传：客户端重连携带 Last-Event-ID（对应 session_events.seq）时，
        #    从持久化事件日志补发断连期间遗漏的事件，并记录 replayed_max_seq 供后续实时队列去重。
        if last_event_id is not None and str(last_event_id).strip():
            try:
                after_seq = int(str(last_event_id).strip())
            except (TypeError, ValueError):
                after_seq = -1
            if after_seq >= 0:
                replayed_max_seq = after_seq
                try:
                    from modules.database.session_events import get_session_event_repo

                    _sse_repo = get_session_event_repo()
                    for ev in _iter_committed_events(_sse_repo, session_id, after_seq):
                        replayed_max_seq = int(ev["_seq"])
                        yield _sse_event(ev, replayed_max_seq)
                except Exception as e:
                    logger.warning(f"[SSE] Last-Event-ID={last_event_id} 断点补发失败 (非致命): {e}")

        # 纯补发模式（无新 question）：补完即结束，避免空问题重复触发思考
        if not question:
            return
        if not last_event_id:
            try:
                from modules.database.session_events import get_session_event_repo

                initial_cursor = get_session_event_repo().last_seq(session_id)
            except (SQLAlchemyError, OSError, RuntimeError, AttributeError) as e:
                logger.debug("[SSE] 无法读取初始回放水位 (%s)", type(e).__name__)
    except GeneratorExit:
        if stream_queue is not None:
            connection_manager.unsubscribe_stream(session_id, stream_queue)
        raise

    queue: asyncio.Queue = asyncio.Queue()

# @link:block FnModulesThinkingApiStreamCallback_044d3d = Structure
    async def callback(event: Dict[str, Any]):
        await queue.put(event)

    system = get_thinking_system()
    await system.start(session_id)

    # 同一个 envelope 对象既经 callback 又经扇出到达（_emit 两条都走）→ 按对象
    # 身份去重。deque 里存对象本身而不是 id()：只存 int 时对象释放后 id 会被复用，
    # 新的一帧可能撞上刚释放的 id 而被误丢。
    seen: Any = _collections.deque(maxlen=256)

    # 与 websocket_chat 对齐：连上就先补发已持久化的投影与待办快照，
    # 否则 SSE 客户端在下一支状态变化前看不到 todos/上下文占用/审批项。
    try:
        from modules.thinking import pending_requests as _pending
        from modules.thinking import projections as _projections
        _projections.push_current(session_id)
        _pending.broadcast(session_id)
    except Exception as e:
        logger.debug(f"[SSE] 补发投影/待办失败 (非致命): {e}")

    task = asyncio.create_task(
        _safe_think(
            system,
            session_id,
            question,
            callback=callback,
            mode=mode,
            client_request_id=client_request_id,
        )
    )

    try:
        while True:
            if request is not None:
                try:
                    if await request.is_disconnected():
                        logger.info(f"[SSE] 客户端已断开，取消会话任务: {session_id}")
                        break
                except (OSError, RuntimeError) as _exc:
                    logger.debug("[_stream_sse] 检测客户端断连失败: %s", _exc)
            if task.done() and queue.empty() and (stream_queue is None or stream_queue.empty()):
                break
            event = None
            try:
                event = queue.get_nowait()              # 调度事件优先，保序
            except asyncio.QueueEmpty:
                if stream_queue is None:
                    await asyncio.sleep(0.05)
                    continue
                try:
                    event = stream_queue.get_nowait()   # 工具/流式/投影/待办
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.05)
                    continue
            if any(e is event for e in seen):
                continue
            seen.append(event)
            seq_val = event.get("_replay_seq")
            if seq_val is None:
                from modules.database.session_events import DURABLE_TYPES as _DURABLE_TYPES
                _durable_only = str(event.get("type") or "") in _DURABLE_TYPES
            else:
                _durable_only = False
            if _durable_only:
                # 兼容只带 _seq 的持久帧：落在已补发水位内则去重，但不触发缺口回放
                _seq_only = event.get("_seq")
                if isinstance(_seq_only, int) and 0 < _seq_only <= replayed_max_seq:
                    continue
            if isinstance(seq_val, int) and seq_val > 0:
                if seq_val <= replayed_max_seq:
                    continue
                try:
                    if seq_val > initial_cursor:
                        from modules.database.session_events import get_session_event_repo

                        start_seq = max(initial_cursor, replayed_max_seq)
                        for row in _iter_committed_events(get_session_event_repo(), session_id, start_seq, seq_val):
                            replayed_max_seq = int(row["_seq"])
                            # 保留实时帧原有字段，补齐的帧使用数据库中的公开形态。
                            yield _sse_event(event if replayed_max_seq == seq_val else row, replayed_max_seq)
                except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
                    logger.warning("[SSE] 回放读取失败，本帧不推进游标 (%s)", type(e).__name__)
                if seq_val <= replayed_max_seq:
                    continue
            yield _sse_event(event)

        if task.done():
            await task
    except Exception as e:
        logger.error(f"SSE流失败: {e}")
        err = _build_event(
            session_id=session_id,
            msg_type="error",
            event="error",
            content="流式处理过程中出现内部错误",
            role="system",
        )
        yield {"event": "error", "data": json.dumps(err, ensure_ascii=False)}
    finally:
        # 客户端断开/正常结束都要注销，否则残留队列会让后续帧一直没人接
        if stream_queue is not None:
            connection_manager.unsubscribe_stream(session_id, stream_queue)
        # SSE 只是另一路出口：若该会话仍有 WS（或其它 SSE）连接，用户仍可应答，
        # 不能因为这一路断开就拒绝审批/取消提问。最后一个出口断开才清理。
        if not connection_manager.has_active_export(session_id):
            _cleanup_session_on_disconnect(session_id, tag="SSE")
        if not task.done():
            # SSE 不像 WS 有「重连后接着跑」：客户端走了就别再耗 token
            task.cancel()
            task.add_done_callback(
                # 取走异常，避免 "Task exception was never retrieved" 噪声
                lambda t: None if t.cancelled() else t.exception()
            )
            # 取消时 think() 的 finally 里那句 await _set_processing(False) 可能来不及
            # 跑完（也回写不了）→ 会话会永远停在“处理中”，之后每个请求都回 busy
            try:
                session = getattr(system, "sessions", {}).get(session_id)
                if session is not None:
                    session["processing"] = False
            except (TypeError, ValueError, KeyError, AttributeError) as e:
                logger.debug(f"[SSE] 重置处理中状态失败 (非致命): {e}")


# @link:block FnModulesThinkingApiStreamSseSessionGet_4068ef = Structure
@router.get("/sse/{session_id}")
async def sse_session_get(
    session_id: str,
    question: str = "",
    last_event_id: str = "",
    request: Request = None,  # type: ignore[assignment]
    mode: Optional[str] = None,
    client_request_id: str = "",
):
    """SSE 流式响应（GET；支持 HTTP Last-Event-ID 断点续传与客户端断开级联取消）"""
    hdr_last_id = request.headers.get("Last-Event-ID", "") if request is not None else ""
    effective_last_id = (hdr_last_id or last_event_id or "").strip()
    if not question and not effective_last_id:
        raise AppError(ErrorCode.BAD_REQUEST, "question 不能为空")
    return EventSourceResponse(
        _stream_sse(
            session_id,
            question,
            last_event_id=effective_last_id or None,
            request=request,
            mode=mode,
            client_request_id=client_request_id,
        )
    )


# @link:block FnModulesThinkingApiStreamGetContext_6e0825 = Structure
@router.get("/context/{session_id}")
async def get_context(session_id: str):
    """获取会话上下文（兼容 CLI: /stream/context/{session_id}）"""
    system = get_thinking_system()
    messages = system.get_context(session_id)
    return {
        "success": True,
        "data": {
            "session_id": session_id,
            "messages": messages,
            "count": len(messages),
        }
    }


# @link:block FnModulesThinkingApiStreamCloseSession_a1cb21 = Structure
@router.delete("/session/{session_id}")
async def close_session(session_id: str):
    """关闭并删除会话（同时清理内存与数据库）"""
    system = get_thinking_system()
    await system.stop(session_id)
    async with system._lock:
        system.sessions.pop(session_id, None)
    repo = system._get_session_repo()
    persisted = True
    persist_error = ""
    if repo:
        try:
            repo.delete_session(session_id)
        except (SQLAlchemyError, OSError, RuntimeError) as e:
            persisted = False
            persist_error = str(e)
            logger.warning(f"[SessionRepo] 删除会话失败 session={session_id}: {e}", exc_info=True)
    # 事件日志随会话一起删除（否则重建同名会话会读到旧轨迹）
    try:
        from modules.database.session_events import get_session_event_repo
        get_session_event_repo().clear(session_id)
    except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
        logger.warning(f"[EventLog] 清理会话事件失败，旧轨迹可能回放 session={session_id}: {e}", exc_info=True)
    _event_buffers.pop(session_id, None)
    _event_seq.pop(session_id, None)
    # 关键修复：清理跨模块的进程内存缓存，防止重新打开/请求时仍加载旧数据。
    # 每项独立 try：一个组件清理失败不能挡住其它组件（§130-5 静默失败纪律）。
    try:
        from modules.thinking.probes.probe_tools import clear_session_guidance
        clear_session_guidance(session_id=session_id)
    except Exception as e:
        logger.warning(f"[close_session] 引导文本清理失败: {e}")
    try:
        # 修正：此前误 import 了不存在的 modules.thinking.model_runner，
        # 导致整块缓存清理从未执行（会话重开后仍读到旧上下文）。
        from modules.thinking.core.model_runner import (
            _session_memory_context, _session_extra_context,
        )
        _session_memory_context.pop(session_id, None)
        _session_extra_context.pop(session_id, None)
    except Exception as e:
        logger.warning(f"[close_session] 模型上下文清理失败: {e}")
    if not persisted:
        return {
            "success": False,
            "error": {"code": "PERSISTENCE_FAILED", "message": f"删除会话持久化失败: {persist_error}"},
            "data": {"message": "会话已从内存移除，但数据库删除失败", "persisted": False},
        }
    return {"success": True, "data": {"message": "会话已删除", "persisted": True}}


# @link:block FnModulesThinkingApiStreamUpdateSessionTitle_ccc92e = Structure
@router.put("/session/{session_id}/title")
async def update_session_title(session_id: str, body: dict = None):
    """重命名会话标题"""
    title = ((body or {}).get("title") or "").strip()
    if not title:
        raise AppError(ErrorCode.BAD_REQUEST, "标题不能为空")
    system = get_thinking_system()
    repo = system._get_session_repo()
    persisted = True
    persist_error = ""
    if repo:
        try:
            repo.set_session_title(session_id, title[:200])
        except (SQLAlchemyError, OSError, RuntimeError) as e:
            persisted = False
            persist_error = str(e)
            logger.warning(f"[SessionRepo] 设置标题失败 session={session_id}: {e}", exc_info=True)
    if not persisted:
        return {
            "success": False,
            "error": {"code": "PERSISTENCE_FAILED", "message": f"更新标题持久化失败: {persist_error}"},
            "data": {"message": "标题更新失败", "title": title[:200], "persisted": False},
        }
    return {"success": True, "data": {"message": "标题已更新", "title": title[:200], "persisted": True}}


# @link:block FnModulesThinkingApiStreamDeleteMessage_c2ccfb = Structure
@router.delete("/sessions/{session_id}/messages/{message_id}")
async def delete_message(session_id: str, message_id: str):
    """删除单条消息（同步更新数据库与 AI 上下文）"""
    system = get_thinking_system()
    # 先从内存（AI 可见上下文）移除（历史会话未加载到内存时跳过，避免 KeyError）
    async with system._lock:
        if session_id in system.sessions:
            msgs = system.sessions[session_id].get("messages", [])
            system.sessions[session_id]["messages"] = [
                m for m in msgs if m.get("id") != message_id
            ]
    # 再从数据库删除（AI 消息联动删除同轮思考过程，防止思考步骤累积）
    repo = system._get_session_repo()
    persisted = True
    persist_error = ""
    if repo:
        try:
            repo.delete_message(session_id, message_id, include_thoughts=True)
        except (SQLAlchemyError, OSError, RuntimeError) as e:
            persisted = False
            persist_error = str(e)
            logger.warning(f"[SessionRepo] 删除消息失败 session={session_id} msg={message_id}: {e}", exc_info=True)
    if not persisted:
        return {
            "success": False,
            "error": {"code": "PERSISTENCE_FAILED", "message": f"删除消息持久化失败: {persist_error}"},
            "data": {"message": "消息已从内存移除，但数据库删除失败", "removed": True, "persisted": False},
        }
    return {
        "success": True,
        "data": {"message": "消息已删除", "removed": True, "persisted": True},
    }


# @link:block FnModulesThinkingApiStreamUpdateMessage_e73faf = Structure
@router.put("/sessions/{session_id}/messages/{message_id}")
async def update_message(session_id: str, message_id: str, body: dict = None):
    """修改单条消息内容（同步更新数据库与 AI 上下文）"""
    content = ((body or {}).get("content") or "").strip()
    if not content:
        raise AppError(ErrorCode.BAD_REQUEST, "内容不能为空")
    system = get_thinking_system()
    # 更新内存（AI 可见上下文）
    async with system._lock:
        msgs = system.sessions.get(session_id, {}).get("messages", [])
        for m in msgs:
            if m.get("id") == message_id:
                m["content"] = content
    # 更新数据库
    repo = system._get_session_repo()
    persisted = True
    persist_error = ""
    if repo:
        try:
            repo.update_message(session_id, message_id, content)
        except (SQLAlchemyError, OSError, RuntimeError) as e:
            persisted = False
            persist_error = str(e)
            logger.warning(f"[SessionRepo] 更新消息失败 session={session_id} msg={message_id}: {e}", exc_info=True)
    if not persisted:
        return {
            "success": False,
            "error": {"code": "PERSISTENCE_FAILED", "message": f"更新消息持久化失败: {persist_error}"},
            "data": {"message": "消息已更新内存，但数据库写入失败", "content": content, "persisted": False},
        }
    return {
        "success": True,
        "data": {"message": "消息已更新", "content": content, "persisted": True},
    }


# @link:block FnModulesThinkingApiStreamGetStatus_61a959 = Structure
@router.get("/status")
async def get_status():
    """获取系统状态"""
    system = get_thinking_system()
    return {"success": True, "data": system.get_status()}


# @link:block FnModulesThinkingApiStreamGetSessions_08fd93 = Structure
@router.get("/sessions")
async def get_sessions():
    """列出所有会话（含历史）"""
    system = get_thinking_system()
    repo = system._get_session_repo()

    # 合并内存中的活跃会话状态
    async with system._lock:
        live_ids = set(system.sessions.keys())

    # 真正“正在使用”的会话 = 有活跃前端出口（WebSocket ∪ SSE）的会话
    active_sessions = set(connection_manager.push_sessions())

    # 从 DB 获取历史会话
    db_sessions = []
    if repo:
        try:
            # 自动清理无消息的空会话：
            # 仅保留有活跃 WS 连接或最近活跃的空会话，其余（含内存里挂着的旧空会话）删除
            repo.delete_empty_sessions(
                exclude_ids=list(active_sessions),
                min_idle_minutes=10,
            )
        except (SQLAlchemyError, OSError, RuntimeError) as e:
            logger.debug(f"[SessionRepo] 清理空会话失败: {e}")
        try:
            db_sessions = repo.get_all_sessions(limit=50)
        except (SQLAlchemyError, OSError, RuntimeError) as e:
            logger.warning(f"[SessionRepo] 查询会话失败: {e}", exc_info=True)
            return {
                "success": False,
                "error": {"code": "STORAGE_ERROR", "message": f"查询会话列表失败: {e}"},
                "data": [],
            }

    for s in db_sessions:
        s["is_live"] = s["session_id"] in live_ids

    return {"success": True, "data": db_sessions}


# @link:block FnModulesThinkingApiStreamGetSessionMessages_25b536 = Structure
@router.get("/sessions/{session_id}/messages")
async def get_session_messages(session_id: str, limit: int = 100, before_id: str = None):
    """获取会话历史消息（DB 为唯一真源；仅在 DB 查询异常时才回退内存兜底）"""
    repo = get_thinking_system()._get_session_repo()
    if not repo:
        return {"success": True, "data": []}
    db_err: Optional[Exception] = None
    try:
        messages = repo.get_messages(
            session_id, limit=limit, before_id=before_id,
            exclude_roles=("thought",), include_delegation=True,
            include_reasoning=True,
        )
        return {"success": True, "data": messages}
    except (SQLAlchemyError, OSError, RuntimeError) as e:
        db_err = e
        logger.warning(f"[SessionRepo] 读取消息失败，尝试内存兜底: {e}", exc_info=True)
    if before_id:
        return {
            "success": False,
            "error": {"code": "STORAGE_ERROR", "message": f"查询历史消息失败: {db_err}"},
            "data": [],
        }
    # 兜底：仅当 DB 不可用/查询异常时用后端内存消息（明确标记 degraded）
    try:
        sys_inst = get_thinking_system()
        mem = sys_inst.sessions.get(session_id, {}).get("messages", [])
        data = [
            {
                "id": m.get("id", ""),
                "role": m.get("role", ""),
                "content": m.get("content", ""),
                "created_at": m.get("timestamp", 0),
            }
            for m in mem[-limit:]
        ]
        return {"success": True, "data": data, "degraded": True}
    except Exception:
        return {
            "success": False,
            "error": {"code": "STORAGE_ERROR", "message": f"查询历史消息失败: {db_err}"},
            "data": [],
        }


# @link:block FnModulesThinkingApiStreamGetSessionEvents_b37e03 = Structure
@router.get("/sessions/{session_id}/events")
async def get_session_events(session_id: str, after_seq: int = 0, limit: int = 500):
    """按 seq 读取会话事件（刷新/重开会话时重建过程视图）。

    与 WS 帧同构：`{type, event, content, data, _seq}`，前端用同一套处理函数回放。
    """
    try:
        from modules.database.session_events import get_session_event_repo
        repo = get_session_event_repo()
        events = repo.list_events(session_id, after_seq=after_seq, limit=limit)
        last_seq = events[-1]["_seq"] if events else max(0, after_seq)
        return {"success": True, "data": {"events": events, "last_seq": last_seq}}
    except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
        logger.warning(f"[EventLog] 读取会话事件失败: {e}", exc_info=True)
        return {
            "success": False,
            "error": {"code": "STORAGE_ERROR", "message": f"读取会话事件失败: {e}"},
            "data": {"events": [], "last_seq": 0},
        }


# @link:block FnModulesThinkingApiStreamStopThinking_091e0f = Structure
@router.post("/stop")
async def stop_thinking(body: dict = None, session_id: str = ""):
    """停止当前思考（HTTP 入口，内部转发到 WebSocket stop）"""
    session_id = session_id or (body or {}).get("session_id", "")
    run_id = str((body or {}).get("run_id") or "")
    system = get_thinking_system()
    if run_id:
        stopped = bool(session_id and await system.stop(session_id, run_id=run_id))
        return {"success": True, "data": {"cancelled": stopped, "message": (
            "已发送停止信号" if stopped else "已忽略过期的 Risk 停止请求"
        )}}
    if session_id:
        await system.stop(session_id)
    else:
        # 先在锁内快照 session_id 列表，释放锁后再逐个 stop（避免持非重入 asyncio.Lock 调 stop 死锁）
        async with system._lock:
            sids = list(system.sessions.keys())
        for sid in sids:
            await system.stop(sid)
    return {"success": True, "data": {"message": "已发送停止信号"}}
