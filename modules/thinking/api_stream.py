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
from datetime import datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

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


class ConnectionManager:
    """WebSocket 连接管理器"""

# @link:block FnModulesThinkingApiStreamInit_8626bb = Structure
    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}
        # SSE 订阅者：session_id → asyncio.Queue 集合。
        # 工具/流式正文/投影/待办这些帧由 model_runner、projections、pending_requests
        # 直接投给 connection_manager（没有 callback 通道）；没有这张表，SSE 客户端
        # 就只看得到调度事件，看不到工具与流式正文。
        self._streams: Dict[str, set] = {}
        self._lock = asyncio.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ── SSE 订阅（与 WebSocket 并行，互不影响） ──

# @link:block FnModulesThinkingApiStreamSubscribeStream_d2b24d = Structure
    def subscribe_stream(self, session_id: str) -> asyncio.Queue:
        """注册一个 SSE 输出队列（同一会话可多个订阅者），返回队列本身。"""
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._streams.setdefault(session_id, set()).add(q)
        # 纯 SSE 会话从未 connect 过 WebSocket，_loop 会是 None →
        # send_json_from_thread 的扇出会被提前 return 掉。订阅时就记下当前循环。
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        return q

# @link:block FnModulesThinkingApiStreamUnsubscribeStream_c7e613 = Structure
    def unsubscribe_stream(self, session_id: str, q: asyncio.Queue) -> None:
        subs = self._streams.get(session_id)
        if not subs:
            return
        subs.discard(q)
        if not subs:
            self._streams.pop(session_id, None)

# @link:block FnModulesThinkingApiStreamHasStream_cf63fa = Structure
    def has_stream(self, session_id: str) -> bool:
        return bool(self._streams.get(session_id))

# @link:block FnModulesThinkingApiStreamStreamSessions_0ccde6 = Structure
    def stream_sessions(self) -> list:
        """当前有 SSE 订阅者的会话（与 active_connections 并列的第二个出口）。"""
        return [sid for sid, subs in self._streams.items() if subs]

# @link:block FnModulesThinkingApiStreamPushSessions_2ea6b8 = Structure
    def push_sessions(self) -> list:
        """所有可推送出口的会话：WebSocket 连接 ∪ SSE 订阅（去重保序）。"""
        out = list(self.active_connections.keys())
        for sid in self.stream_sessions():
            if sid not in out:
                out.append(sid)
        return out

# @link:block FnModulesThinkingApiStreamFanoutStreams_a778a5 = Structure
    def _fanout_streams(self, session_id: str, data: dict) -> None:
        """把一帧投给该会话的 SSE 订阅者（只能在事件循环线程上调用）。"""
        for q in list(self._streams.get(session_id) or ()):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                # 客户端读得比生成慢：丢弃旧帧也没用，这里只记一笔，不阻塞思考
                logger.debug(f"[ConnectionManager] SSE 队列满，丢弃一帧: {session_id[:8]}")

# @link:block FnModulesThinkingApiStreamConnect_73a5f3 = Structure
    async def connect(self, session_id: str, websocket: WebSocket):
        await websocket.accept()
        async with self._lock:
            # 同 session 已有连接（重复连接/会话接管）：先关闭旧连接，
            # 避免"顶掉原连接"后旧连接仍能继续收发消息（会话劫持残留）
            old = self.active_connections.get(session_id)
            if old is not None and old is not websocket:
                # fire-and-forget 关闭：不在锁内 await（starlette close 会等待对端确认，
                # 旧客户端不响应会永久阻塞锁 → 整个连接管理器瘫痪）
                try:
                    asyncio.create_task(self._close_old_connection(old))
                except Exception as _swallowed_err:
                    logger.debug(f"[connect] ignored Exception: {_swallowed_err}")
            self.active_connections[session_id] = websocket
            self._loop = asyncio.get_running_loop()

# @link:block FnModulesThinkingApiStreamCloseOldConnection_1acf14 = Structure
    async def _close_old_connection(self, old: WebSocket):
        """关闭被接管的旧连接（带超时，fire-and-forget）"""
        try:
            await asyncio.wait_for(
                old.close(code=4000, reason="session 已被新连接接管"),
                timeout=2.0,
            )
        except Exception as _swallowed_err:
            logger.debug(f"[_close_old_connection] ignored Exception: {_swallowed_err}")

# @link:block FnModulesThinkingApiStreamDisconnect_63e004 = Structure
    async def disconnect(self, session_id: str, websocket: WebSocket = None) -> bool:
        """断开连接。

        会话接管时旧连接的 finally 也会走到这里：必须校验它就是要移除的**当前**
        连接，否则旧连接会把新登记的连接删掉，导致新连接收不到任何帧，并误清
        新会话的待审批/待提问。返回是否真的移除了当前出口。
        """
        async with self._lock:
            current = self.active_connections.get(session_id)
            if current is None or (websocket is not None and current is not websocket):
                return False
            del self.active_connections[session_id]
            return True

# @link:block FnModulesThinkingApiStreamHasActiveExport_5d26a4 = Structure
    def has_active_export(self, session_id: str) -> bool:
        """该会话是否还有其它可应答出口（WS 连接或 SSE 订阅）。"""
        return session_id in self.active_connections or self.has_stream(session_id)

# @link:block FnModulesThinkingApiStreamSendJson_4d9cc1 = Structure
    async def send_json(self, session_id: str, data: dict):
        # SSE 与 WebSocket 是两种出口，互不依赖：先扇出再发 WS
        self._fanout_streams(session_id, data)
        async with self._lock:
            websocket = self.active_connections.get(session_id)
            if websocket:
                try:
                    await websocket.send_json(data)
                except Exception:
                    # 连接已关闭/客户端断开（如 voice 会话瞬时连接）→ 移除残留连接，避免重复报错
                    self.active_connections.pop(session_id, None)

# @link:block FnModulesThinkingApiStreamSendJsonFromThread_318589 = Structure
    def send_json_from_thread(self, session_id: str, data: dict, timeout: float = 5.0) -> bool:
        """从非事件循环线程安全地发送 WebSocket 消息

        使用 run_coroutine_threadsafe 将发送调度到 uvicorn 事件循环。
        返回 True 表示发送成功，False 表示无连接或发送失败。
        """
        if not self._loop or self._loop.is_closed():
            logger.warning("[ConnectionManager] send_json_from_thread: 无可用事件循环")
            return False
        # 纯 SSE 客户端没有 WebSocket 连接，但有流订阅者 → 仍算「有出口」
        if session_id not in self.active_connections and not self.has_stream(session_id):
            logger.debug(f"[ConnectionManager] send_json_from_thread: session {session_id[:8]} 无活跃连接")
            return False

# @link:block FnModulesThinkingApiStreamSend_0e0e7a = Structure
        async def _send():
            self._fanout_streams(session_id, data)
            async with self._lock:
                ws = self.active_connections.get(session_id)
                if ws:
                    try:
                        await ws.send_json(data)
                        return True
                    except Exception:
                        # 连接已关闭 → 移除残留连接
                        self.active_connections.pop(session_id, None)
                # WS 没有/已断：只要还有 SSE 订阅者，这帧就算没白推
                return self.has_stream(session_id)

        # 已在事件循环线程上调用（如模型流式推理内 _push_reasoning）：不能再走
        # run_coroutine_threadsafe + future.result() 同步阻塞——否则会阻塞事件循环自身，
        # _send 永远无法被调度执行，5s 后超时（TimeoutError，空消息），对话即报错。
        # 改为调度到循环异步执行（fire-and-forget），不阻塞当前协程。
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop is not None and current_loop is self._loop:
# @link:block FnModulesThinkingApiStreamFireAndForget_9c140c = Structure
            async def _fire_and_forget():
                try:
                    await _send()
                except BaseException as _swallowed_err:
                    logger.debug(f"[_fire_and_forget] ignored BaseException: {_swallowed_err}")
            asyncio.create_task(_fire_and_forget())
            return True

        try:
            future = asyncio.run_coroutine_threadsafe(_send(), self._loop)
            return future.result(timeout=timeout)
        except Exception as e:
            logger.error(f"[ConnectionManager] send_json_from_thread 失败: {e}")
            return False

# @link:block FnModulesThinkingApiStreamBroadcast_4670d1 = Structure
    async def broadcast(self, data: dict):
        for session_id in self.push_sessions():
            await self.send_json(session_id, data)


connection_manager = ConnectionManager()


# @link:block FnModulesThinkingApiStreamWsAuthOk_e49337 = Structure
def _ws_auth_ok(websocket: WebSocket) -> bool:
    """WebSocket 握手鉴权（与 HTTP 中间件 api_key_middleware 行为一致）。

    - SIMPLE_API_KEY 未配置（开发模式）→ 放行
    - 已配置 → 校验 X-API-Key header 或 ?api_key= 查询参数（hmac 常量时间比较）

    浏览器原生 WebSocket 无法设置自定义 header，故前端走 query 参数；
    CLI（aiohttp）带 X-API-Key header。
    """
    try:
        from config.settings import settings as _cfg
        expected = getattr(_cfg, "SIMPLE_API_KEY", "") or ""
    except Exception:
        expected = ""
    if not expected:
        return True
    import hmac
    header_key = websocket.headers.get("x-api-key") or ""
    query_key = websocket.query_params.get("api_key") or ""
    if header_key and hmac.compare_digest(header_key, expected):
        return True
    if query_key and hmac.compare_digest(query_key, expected):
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
    except Exception:
        pass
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
        seq = get_session_event_repo().append_envelope(session_id, envelope)
    except Exception as e:
        logger.debug(f"[EventLog] 事件落库失败 (非致命): {e}")
    if seq is None:
        seq = _event_seq.get(session_id, 0) + 1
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


class StreamThinkingSystem:
    """流式会话系统（接入真实调度链 + 自动记忆提取）"""

# @link:block FnModulesThinkingApiStreamInit_7e27f0 = Structure
    def __init__(self):
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self._running = False
        self._lock = asyncio.Lock()
        # 惰性导入（原因见文件顶部说明）：此处两模块必已加载完毕，
        # 只走 sys.modules 命中，无额外开销。
        from modules.thinking.multi_model_orchestrator import MultiModelOrchestrator
        self._orchestrator = MultiModelOrchestrator()
        self._session_repo = None  # 延迟初始化

# @link:block FnModulesThinkingApiStreamGetSessionRepo_f959ad = Structure
    def _get_session_repo(self):
        # getattr 兜底：部分构造路径（如单测直接实例化）未初始化该属性，
        # 直接访问 self._session_repo 会抛 AttributeError
        if getattr(self, "_session_repo", None) is None:
            try:
                from modules.database.session_repo import get_session_repo
                self._session_repo = get_session_repo()
            except Exception as e:
                logger.debug(f"[SessionRepo] 初始化失败 (非致命): {e}")
        return getattr(self, "_session_repo", None)

# @link:block FnModulesThinkingApiStreamCreateSession_b1eb0c = Structure
    async def create_session(self) -> str:
        session_id = str(uuid.uuid4())
        await self.start(session_id)
        return session_id

# @link:block FnModulesThinkingApiStreamStart_427a4e = Structure
    async def start(self, session_id: str):
        async with self._lock:
            if session_id not in self.sessions:
                self.sessions[session_id] = {
                    "created_at": datetime.now().isoformat(),
                    "messages": [],
                    "running": True,
                    "processing": False,
                    "_last_extracted": 0,  # 上次提取事件时处理到的消息数
                }
                # 从 SQLite 恢复历史消息（重连场景）
                repo = self._get_session_repo()
                if repo:
                    try:
                        # 恢复条数随「上下文管理」配置（不再硬编码 50 条）
                        from modules.thinking.context.dialog_memory import history_read_limit
                        recent = repo.get_recent_messages(session_id, limit=history_read_limit())
                        if recent:
                            # 过滤思考步骤（thought/process/mental），只恢复真实对话，避免污染模型上下文
                            recent = [m for m in recent if m["role"] not in _NON_DIALOG_ROLES]
                            self.sessions[session_id]["messages"] = [
                                {"role": m["role"], "content": m["content"], "timestamp": 0,
                                 "id": m.get("id", "")}
                                for m in recent
                            ]
                            logger.info(f"[SessionRepo] 恢复 {len(recent)} 条历史消息: session={session_id[:8]}")
                    except Exception as e:
                        logger.debug(f"[SessionRepo] 恢复消息失败: {e}")
            else:
                self.sessions[session_id]["running"] = True
            self.sessions[session_id]["started_at"] = time.time()
        self._running = True

        # 持久化会话到 SQLite
        repo = self._get_session_repo()
        if repo:
            try:
                repo.create_session(session_id)
            except Exception as e:
                logger.debug(f"[SessionRepo] 创建会话记录失败: {e}")

        # SessionLifecycle 由 orchestrator 内部创建，无需提前创建

        # T1: 会话启动预加载核心记忆 (fire-and-forget, 不阻塞)
        asyncio.create_task(self._preload_session_memories(session_id))

# @link:block FnModulesThinkingApiStreamPreloadSessionMemories_d9f30f = Structure
    async def _preload_session_memories(self, session_id: str):
        """T1: 会话记忆由 EventReducer 在结束后处理，无需预加载"""
        pass

# @link:block FnModulesThinkingApiStreamStop_88e990 = Structure
    async def stop(self, session_id: str = ""):
        async with self._lock:
            if session_id:
                if session_id in self.sessions:
                    self.sessions[session_id]["running"] = False
                    # 取消正在运行的调度任务
                    task = self.sessions[session_id].get("scheduler_task")
                    if task and not task.done():
                        task.cancel()
            else:
                self._running = False

# @link:block FnModulesThinkingApiStreamAppendMessage_5b6b39 = Structure
    async def _append_message(self, session_id: str, role: str, content: str,
                              tier: str = "", identity_name: str = "") -> str:
        """追加消息到内存并持久化，返回消息 ID。

        identity_name 必须随消息落库：切换人设后历史不能整体回退成默认「总指挥」。
        """
        msg_id = ""
        msg_index = -1
        async with self._lock:
            if session_id not in self.sessions:
                return ""
            msgs = self.sessions[session_id]["messages"]
            # user 消息去重：busy 时已保存、retry 重发同内容 → 不重复入库（保证会话历史唯一）
            if role == "user" and msgs and msgs[-1].get("role") == "user" and msgs[-1].get("content") == content:
                return msgs[-1].get("id", "")
            msgs.append(
                {
                    "role": role,
                    "content": content,
                    "timestamp": time.time(),
                    "id": "",
                }
            )
            self.sessions[session_id]["messages"] = msgs[-200:]
            msg_index = len(self.sessions[session_id]["messages"]) - 1

        # 持久化到 SQLite（身份名随消息落库，切人设不改历史发言者）
        repo = self._get_session_repo()
        if repo:
            try:
                metadata = {"identity_name": identity_name} if identity_name else None
                msg_id = repo.save_message(
                    session_id, role, content, tier=tier, metadata=metadata,
                )
                # 记忆提炼计数：带身份的消息累加到该 owner，达阈值后异步总结（取代旧的每轮两链）
                if msg_id and identity_name and role not in ("system", "tool"):
                    try:
                        from modules.memory.threshold_extract import record_message
                        if record_message(repo, identity_name, msg_id):
                            asyncio.create_task(self.maybe_extract_memory(session_id))
                    except Exception as e:
                        logger.debug(f"[事件记忆] 计数失败 (非致命): {e}")
            except Exception as e:
                logger.debug(f"[SessionRepo] 保存消息失败: {e}")
        if msg_id and session_id in self.sessions and msg_index >= 0:
            # 按索引回填消息 ID（避免并发追加时误改最后一条）
            async with self._lock:
                msgs = self.sessions[session_id].get("messages", [])
                if msg_index < len(msgs):
                    msgs[msg_index]["id"] = msg_id
        return msg_id

# @link:block FnModulesThinkingApiStreamPersistThought_d58f84 = Structure
    async def _persist_thought(self, session_id: str, content: str, tier: str = "",
                               identity_name: str = "", entry_type: str = "") -> None:
        """持久化思考步骤到 DB（供前端切换会话后恢复展示）。

        只写 SQLite、不写入内存 messages —— 内存 messages 用于组装模型上下文
        （think() 的 context / 【对话历史】），思考步骤不应污染 AI 看到的对话。

        entry_type 必须一起落库：恢复时靠它区分「过程推理」与「最终回复」，
        否则主管/专家的最终回复会被当成思考吞进大模型回复的思考区
        （见 docs/ERRORS_AND_FIXES.md §101）。
        """
        repo = self._get_session_repo()
        if not repo:
            return
        metadata = {}
        if identity_name:
            metadata["identity_name"] = identity_name
        if entry_type:
            metadata["entry_type"] = entry_type
        try:
            repo.save_message(session_id, "thought", content, tier=tier,
                              metadata=metadata or None)
        except Exception as e:
            logger.debug(f"[SessionRepo] 保存思考步骤失败: {e}")

# @link:block FnModulesThinkingApiStreamPersistProcess_e5a501 = Structure
    async def _persist_process(self, session_id: str, flow_text: str,
                               runners_snapshot: dict = None) -> None:
        """持久化一轮思考过程流（连续思考 + 调度语言 + 模型状态快照）到 DB。

        前端切换会话后据此重建"过程流"面板（不随思考结束消失）。
        """
        repo = self._get_session_repo()
        if not repo:
            return
        if not (flow_text or runners_snapshot):
            return
        import json as _json
        metadata = {}
        if runners_snapshot:
            metadata["runners"] = runners_snapshot
        try:
            repo.save_message(session_id, "process", flow_text or "",
                              tier="process",
                              metadata=metadata if metadata else None)
        except Exception as e:
            logger.debug(f"[SessionRepo] 保存过程流失败: {e}")

# @link:block FnModulesThinkingApiStreamCollectProcessSnapshot_ca3edf = Structure
    def _collect_process_snapshot(self, session_id: str) -> dict:
        """收集本轮运行的模型状态快照（含每模型上下文占用），供前端重建面板。

        Phase 4 起构建逻辑收敛到 `projections.build_runners`：同一个快照既用于
        持久化过程流，也作为 `runners` 投影推送，避免两处各维护一份形状。
        """
        from modules.thinking.projections import build_runners
        return build_runners(session_id)

# @link:block FnModulesThinkingApiStreamBudgetTrim_020104 = Structure
    def _budget_trim(self, messages: List[Dict[str, Any]], ratio: Optional[float] = None) -> List[Dict[str, Any]]:
        """按设置页的上下文口径从最新往回保留消息（委托公共层，纯函数不修改存储）

        ratio 缺省时从 settings 读取（含 CONTEXT_LIMIT_MODE 的条数/token/窗口比例三种口径）。
        """
        from modules.thinking.context.dialog_memory import budget_trim
        return budget_trim(messages, ratio=ratio)

# @link:block FnModulesThinkingApiStreamLoadDialogFromDb_c16e6d = Structure
    def _load_dialog_from_db(self, session_id: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """从 DB 读取真实对话（委托公共层，DB 为唯一真源）

        limit 缺省时按设置页的上下文口径读取，不再硬编码 100 条。
        """
        from modules.thinking.context.dialog_memory import load_dialog_from_db
        return load_dialog_from_db(session_id, limit=limit)

# @link:block FnModulesThinkingApiStreamEmit_9fd2ee = Structure
    async def _emit(
            self,
            session_id: str,
            envelope: Dict[str, Any],
            callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ):
        # ── 记录事件到缓冲区（供增量同步 + 断线重连补偿） ──
        _record_event(session_id, envelope)
        if callback:
            await callback(envelope)
        # WebSocket 路径：通过 connection_manager 发送
        try:
            await connection_manager.send_json(session_id, envelope)
        except Exception as e:
            logger.debug(f"[WebSocket] 发送失败 (非致命): {e}")

# @link:block FnModulesThinkingApiStreamSetProcessing_2f0de8 = Structure
    async def _set_processing(self, session_id: str, processing: bool):
        async with self._lock:
            if session_id in self.sessions:
                self.sessions[session_id]["processing"] = processing

# @link:block FnModulesThinkingApiStreamIsProcessing_b5600c = Structure
    async def _is_processing(self, session_id: str) -> bool:
        async with self._lock:
            session = self.sessions.get(session_id)
            return bool(session and session.get("processing"))

# @link:block FnModulesThinkingApiStreamFormatSchedulerEvent_be393b = Structure
    def _format_scheduler_event(self, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        event_type = event.get("type") or event.get("event_type", "event")
        action = event.get("action", "")
        target = event.get("target", "")
        source = event.get("source", "")
        success = bool(event.get("success", True))
        dialog_tier = ""
        model_id = ""
        identity_name = ""
        tier_labels = {"large": "[总指挥]", "supervisor": "[主管]", "expert": "[专家]", "user": "[用户]"}

        if event_type == "tool_call":
            content = f"工具 {target} {action} {'成功' if success else '失败'}"
        elif event_type == "model_comm":
            payload = event.get("payload", {})
            metadata = payload.get("metadata", {})
            msg_type = payload.get("msg_type", "")
            tier = metadata.get("tier") or payload.get("tier", payload.get("sender_tier", "unknown"))
            payload.get("phase", "comm")
            detail = payload.get("detail", "")
            sender = payload.get("sender", source)
            recipient = payload.get("recipient", target)

            if msg_type == "broadcast" and metadata.get("dialog_id"):
                raw_content = payload.get("content", "")
                dialog_tier = tier
                if isinstance(raw_content, dict):
                    dialog_text = raw_content.get("content", "")
                    entry_type = raw_content.get("entry_type", "")
                    round_num = raw_content.get("round", 0)
                else:
                    dialog_text = str(raw_content)
                    entry_type = ""
                    round_num = 0
                # 跳过空内容的轮次（模型只调 continue_thinking 不输出文字）
                if not dialog_text.strip():
                    return None
                tier_labels = {"large": "[总指挥]", "supervisor": "[主管]", "expert": "[专家]", "user": "[用户]"}
                tier_icons = {"large": "🧠", "supervisor": "📊", "expert": "🔧", "user": "👤"}
                # model_id 和 metadata 在 raw_content（payload.content）里
                model_id = raw_content.get("model_id", "") if isinstance(raw_content, dict) else ""
                entry_meta = raw_content.get("metadata", {}) if isinstance(raw_content, dict) else {}
                # 优先用广播自带的真实人设名（自定义主管/专家由 write_response 写入 metadata），
                # 找不到再回退按 model_id 查内置 roles.yaml —— 否则自定义人设会显示成通用「主管/专家」
                identity_name = (
                    (entry_meta or {}).get("identity_name")
                    or raw_content.get("identity_name")
                    or _resolve_identity_name(model_id)
                )
                if identity_name:
                    label = f"[{identity_name}]"
                else:
                    label = tier_labels.get(dialog_tier, f"[{dialog_tier}]")
                # 如果有所属主管（expert 由 supervisor 委托），显示上级名称
                return_to_model_id = entry_meta.get("return_to_model_id", "")
                if return_to_model_id and dialog_tier == "expert":
                    parent_name = _resolve_identity_name(return_to_model_id)
                    if parent_name:
                        label = f"[{parent_name}→{identity_name}]"
                icon = tier_icons.get(dialog_tier, "")
                # 专家输出截断：保留足够上下文供 TUI 展示
                if dialog_tier == "expert" and len(dialog_text) > 2000:
                    dialog_text = dialog_text[:2000] + "…"
                type_tag = {"thought": f"R{round_num}", "response": "回复"}.get(entry_type, "")
                if type_tag:
                    content = f"{icon} {label} [{type_tag}] {dialog_text}"
                else:
                    content = f"{icon} {label} {dialog_text}"
                dialog_tier = dialog_tier
            elif metadata.get("event") == "preliminary_response":
                raw_content = payload.get("content", "")
                if isinstance(raw_content, dict):
                    prelim_text = raw_content.get("content", str(raw_content))
                else:
                    prelim_text = str(raw_content)
                content = f"[preliminary] {prelim_text}"
            else:
                content = f"[{tier}] {sender} → {recipient}: {action}"
                if detail:
                    content = f"[{tier}] {detail[:120]}"
        elif event_type == "model_stage":
            content = f"模型阶段 {action} ({target})"
        elif event_type == "module":
            content = f"模块 {target} {action} {'成功' if success else '失败'}"
        elif event_type == "security":
            payload = event.get("payload", {})
            detail = payload.get("detail", "")
            duration = payload.get("duration_ms", 0)
            duration_str = f" ({duration}ms)" if duration else ""
            if detail:
                content = f"[安全审查] {target} {action}{duration_str} — {detail}"
            else:
                content = f"[安全审查] {target} {action}{duration_str}"
            if "等待用户审批" in action:
                logger.info(f"[API] 安全审批事件格式化: target={target}, request_id={payload.get('request_id', '')}")
        elif event_type == "scheduler":
            content = f"调度 {action}"
        else:
            content = f"{source or event_type} {action} {target}".strip()

        result_data = {
            "stage_event": event,
            "source": source,
            "event_type": event_type,
            "action": action,
            "target": target,
            "success": success,
            "latency_ms": event.get("latency_ms", 0),
            "payload": event.get("payload", {}),
            "trace_id": event.get("trace_id", ""),
        }
        if dialog_tier:
            result_data["dialog_tier"] = dialog_tier
        # 广播条目类型（thought/response/user_input）：前端据此区分"过程流"与"最终气泡"
        _entry_type = ""
        if event_type == "model_comm":
            try:
                _ec = event.get("payload", {}).get("content") or {}
                if isinstance(_ec, dict):
                    _entry_type = _ec.get("entry_type", "")
            except Exception as _swallowed_err:
                logger.debug(f"[_format_scheduler_event] ignored Exception: {_swallowed_err}")
            result_data["entry_type"] = _entry_type
        # 身份信息：供前端渲染不同的头像/名字（如 代码主管 / 总指挥）
        if event_type == "model_comm":
            result_data["model_id"] = model_id
            if identity_name:
                result_data["identity_name"] = identity_name
            else:
                result_data["identity_name"] = tier_labels.get(dialog_tier, dialog_tier) if dialog_tier else ""
        return {
            "content": content,
            "data": result_data,
        }

# @link:block FnModulesThinkingApiStreamInjectUserInterjection_713bb0 = Structure
    async def _inject_user_interjection(self, session_id: str, user_input: str) -> bool:
        """busy 时把用户插话直接注入正在等待子任务的大模型 runner。

        大模型派发后会在 _wait_for_wakeup_event 等待子结果，且已订阅自己 model_id 的
        MessageBus channel；本方法向该 channel 发 action=user_input 消息，runner 会
        被立即唤醒并把插话作为新输入注入下一轮思考（与子结果走同一唤醒机制）。

        Returns:
            True = 找到活跃大模型 runner 并成功注入；False = 无 runner 可注入（走原有重发）
        """
        try:
            from modules.thinking.core.model_runner import get_runner_manager
            from modules.thinking.communication.message_bus import (
                Message, MessageType, get_message_bus,
            )
            mgr = get_runner_manager(session_id)
            runners = mgr.get_active_runners()
            large_runner = None
            large_id = ""
            for mid, r in runners.items():
                if getattr(r, "tier", "") == "large" and getattr(r, "_running", False):
                    large_runner = r
                    large_id = mid
                    break
            if not large_runner:
                return False
            # 用 runner 的 session 隔离地址投递（与 ModelRunner 的收发地址一致），
            # 否则插话发到裸 model_id，隔离后的 runner 收不到。
            # 只接受非空字符串返回值（测试桩/MagicMock 可能返回非字符串，回退裸 id）。
            recipient = large_id
            _get_addr = getattr(large_runner, "_get_bus_addr", None)
            if callable(_get_addr):
                try:
                    _addr = _get_addr()
                    if isinstance(_addr, str) and _addr:
                        recipient = _addr
                except Exception:
                    pass
            msg = Message(
                msg_type=MessageType.SYSTEM,
                sender="user",
                recipient=recipient,
                content={"action": "user_input", "content": user_input},
            )
            await get_message_bus().send(msg)
            logger.info(f"[api_stream] 用户插话已注入大模型 runner {large_id} (addr={recipient}): {user_input[:40]}")
            return True
        except Exception as e:
            logger.debug(f"[api_stream] 用户插话注入失败: {e}")
            return False

# @link:block FnModulesThinkingApiStreamThink_56d75f = Structure
    async def think(
            self,
            session_id: str,
            user_input: str,
            callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> str:
        """执行真实调度链并按事件流输出"""
        if session_id not in self.sessions:
            await self.start(session_id)

        if await self._is_processing(session_id):
            # busy：不再丢弃，保存用户消息保证会话历史完整（_append_message 对连续重复去重）
            busy_msg_id = ""
            try:
                busy_msg_id = await self._append_message(session_id, "user", user_input)
            except Exception as _swallowed_err:
                logger.debug(f"[think] ignored Exception: {_swallowed_err}")
            # 尝试把插话直接注入正在等待子任务的大模型 runner（真实时插话）。
            # 注入成功 → 前端不必重发（interjected=True）；失败 → 走原有 2.5s 重发。
            interjected = await self._inject_user_interjection(session_id, user_input)
            await self._emit(
                session_id,
                _build_event(
                    session_id=session_id,
                    msg_type="ack",
                    event="busy",
                    content="会话正在处理中" + ("，你的消息已加入本轮思考" if interjected else "，请稍后"),
                    role="system",
                    data={"message_id": busy_msg_id, "interjected": interjected},
                ),
                callback,
            )
            return ""

        await self._set_processing(session_id, True)
        async with self._lock:
            if session_id in self.sessions:
                # 重置本轮思考计时：elapsed 从当前任务开始算，而非整个会话连接
                self.sessions[session_id]["started_at"] = time.time()
        user_msg_id = await self._append_message(session_id, "user", user_input)

        try:
            await self._emit(
                session_id,
                _build_event(
                    session_id=session_id,
                    msg_type="ack",
                    event="received",
                    content="已接收请求，开始处理",
                    role="system",
                    data={"message_id": user_msg_id},
                ),
                callback,
            )
            # 用户消息入事件表（durable，只存 id）：回放时用它给工具事件定位
            # “发生在哪条消息之后”，刷新后工具卡片才能回到原来的位置。
            # 前端没有 user_message 处理器，实时帧会被忽略（只为落库），开销可忽略。
            if user_msg_id:
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="user_message",
                        event="user_message",
                        content="",
                        role="user",
                        data={"message_id": user_msg_id},
                    ),
                    callback,
                )

            # DB 为唯一真源；注入模型的上下文按 token 预算截断（纯读取视图，
            # 不裁剪内存/DB，超窗口的旧消息前端仍可见，只是不注入模型）
            context_messages = self.get_context(session_id)
            model_context = self._budget_trim(context_messages)
            short_term_memory = [m.get("content", "") for m in model_context[-6:]]
            scheduler_context = [
                {"role": m.get("role", ""), "content": m.get("content", ""), "timestamp": m.get("timestamp", 0.0)}
                for m in model_context[-8:]
            ]

            loop = asyncio.get_running_loop()
            stage_queue: asyncio.Queue = asyncio.Queue()
            streamed_stage_count = 0

# @link:block FnModulesThinkingApiStreamSchedulerEventCallback_675370 = Structure
            def scheduler_event_callback(event: Dict[str, Any]):
                try:
                    loop.call_soon_threadsafe(stage_queue.put_nowait, event)
                except Exception as e:
                    logger.debug(f"[调度回调] 事件投递失败 (非致命): {e}")

            try:
                from modules.thinking.communication import get_message_bus
                # per-session 注册：多会话并行时各会话的 broadcast 只进自己的 stage_queue，
                # 不再共用全局 emitter（后者会被后启动的会话覆盖导致串台）。
                get_message_bus().set_event_emitter(
                    scheduler_event_callback, session_id=session_id
                )
            except Exception as e:
                logger.warning(f"[消息总线] 设置事件发射器失败 (非致命): {e}")

            # 注入安全门控事件回调 — 按 session 精确路由，交互事件只进本会话队列，
            # 避免多会话并行时后注册覆盖前者导致先启动会话的提问/审批丢失卡死。
            try:
                from infra.security_gate import set_security_event_callback
                set_security_event_callback(scheduler_event_callback, session_id=session_id)
            except Exception as e:
                logger.warning(f"[安全门控] 设置事件回调失败 (非致命): {e}")

            async with self._lock:
                session_data = self.sessions.get(session_id, {})
                model_id = session_data.get("model_id", "large_primary")

            # 统一握手：LLM 前确认前端可达（对话级）。前端断线瞬间跳过本轮调用，避免白耗 token。
            try:
                from modules.thinking.frontend_channel import confirm_frontend_connection
                if not confirm_frontend_connection(session_id):
                    await self._emit(
                        session_id,
                        _build_event(
                            session_id=session_id,
                            msg_type="error",
                            event="connection_lost",
                            content="前端连接已断开，本轮请求已跳过，可在重连后重试",
                            role="system",
                        ),
                        callback,
                    )
                    return ""
            except Exception as e:
                logger.debug(f"[api_stream] 对话握手失败 (非致命): {e}")

            scheduler_task = asyncio.create_task(
                self._orchestrator.process(
                    user_input,
                    scheduler_context,
                    short_term_memory,
                    scheduler_event_callback,
                    session_id,
                    model_id=model_id,
                )
            )
            # 存储任务引用以便 stop() 可以取消
            self.sessions[session_id]["scheduler_task"] = scheduler_task

            last_progress_emit = 0.0
            _last_bc_identity = None  # 连续同角色广播合并：只在首次显示标签
            # 上下文占用：窗口大小由配置决定（不硬编码），tokens 保持最近一次有效值
            # （large 仅在构建 prompt 时更新，若其恰好不 running 就重置为 0，前端会闪烁/消失）
            last_ctx_tokens = 0
            last_ctx_window = _resolve_context_window("large")
            while True:
                if scheduler_task.done() and stage_queue.empty():
                    break
                now = time.time()
                if now - last_progress_emit >= 1.0:
                    last_progress_emit = now
                    current_phase = "scheduler_running" if not scheduler_task.done() else "finalizing"

                    # 收集活跃专家名称 + 上下文窗口占用
                    active_experts = []
                    active_supervisors = []
                    large_model_info = {}
                    context_tokens = last_ctx_tokens
                    context_window_size = last_ctx_window
                    try:
                        from modules.thinking.core.model_runner import _runner_managers, _runner_managers_lock
                        with _runner_managers_lock:
                            rm = _runner_managers.get(session_id)
                        if rm:
                            for runner_info in rm.list_runners():
                                tier = runner_info.get("tier", "")
                                running = runner_info.get("running", False)
                                name = runner_info.get("name") or runner_info.get("role", "")
                                role = runner_info.get("role", "")
                                model_id = runner_info.get("model_id", "")
                                # 大模型身份
                                if tier == "large":
                                    _win = runner_info.get("context_window_size", 0) or 0
                                    if _win:
                                        # 窗口大小由身份/配置决定，不随 running 变化
                                        last_ctx_window = _win
                                    if running:
                                        _tok = runner_info.get("context_tokens", 0) or 0
                                        if _tok:
                                            last_ctx_tokens = _tok
                                        context_tokens = last_ctx_tokens
                                        context_window_size = last_ctx_window
                                    large_model_info = {
                                        "name": name,
                                        "role": role,
                                        "model_id": model_id,
                                        "active_skill": runner_info.get("active_skill", ""),
                                        "status": runner_info.get("status", ""),
                                        "status_detail": runner_info.get("status_detail", ""),
                                        "round": runner_info.get("round", 0),
                                        "max_turns": runner_info.get("max_turns", 0),
                                        "react_loop": runner_info.get("react_loop"),
                                        "think_loop": runner_info.get("think_loop"),
                                        "last_thought": runner_info.get("last_thought", ""),
                                        "context_tokens": runner_info.get("context_tokens", 0),
                                        "context_window_size": runner_info.get("context_window_size", 0),
                                    }
                                # 主管
                                elif tier == "supervisor" and running:
                                    # supervisor = 委托方（总指挥）model_id —— 让前端把主管挂到总指挥下
                                    supervisor = runner_info.get("supervisor", "")
                                    active_supervisors.append({
                                        "name": name,
                                        "role": role,
                                        "model_id": model_id,
                                        "supervisor": supervisor,
                                        "status": runner_info.get("status", ""),
                                        "status_detail": runner_info.get("status_detail", ""),
                                        "round": runner_info.get("round", 0),
                                        "max_turns": runner_info.get("max_turns", 0),
                                        "react_loop": runner_info.get("react_loop"),
                                        "think_loop": runner_info.get("think_loop"),
                                        "last_thought": runner_info.get("last_thought", ""),
                                        "context_tokens": runner_info.get("context_tokens", 0),
                                        "context_window_size": runner_info.get("context_window_size", 0),
                                    })
                                # 专家（带上所属主管）
                                elif tier == "expert" and running:
                                    # 从 runner 的 supervisor_chain 获取所属主管
                                    supervisor = runner_info.get("supervisor", "")
                                    active_experts.append({
                                        "name": name,
                                        "role": role,
                                        "model_id": model_id,
                                        "supervisor": supervisor,
                                        "status": runner_info.get("status", ""),
                                        "status_detail": runner_info.get("status_detail", ""),
                                        "round": runner_info.get("round", 0),
                                        "max_turns": runner_info.get("max_turns", 0),
                                        "react_loop": runner_info.get("react_loop"),
                                        "think_loop": runner_info.get("think_loop"),
                                        "last_thought": runner_info.get("last_thought", ""),
                                        "context_tokens": runner_info.get("context_tokens", 0),
                                        "context_window_size": runner_info.get("context_window_size", 0),
                                    })
                    except Exception as e:
                        logger.debug(f"[活跃专家] 收集状态失败 (非致命): {e}")

                    await self._emit(
                        session_id,
                        _build_event(
                            session_id=session_id,
                            msg_type="status",
                            event="thinking_progress",
                            content=f"思考中 {int(now - self.sessions.get(session_id, {}).get('started_at', now))}s",
                            role="system",
                            data={
                                "phase": current_phase,
                                "badge": {
                                    "scheduler_running": "调度中",
                                    "finalizing": "收尾中",
                                }.get(current_phase, "思考中"),
                                "elapsed_s": int(now - self.sessions.get(session_id, {}).get('started_at', now)),
                                "queue_size": stage_queue.qsize(),
                                "running": not scheduler_task.done(),
                                "active_experts": active_experts,
                                "active_supervisors": active_supervisors,
                                "large_model": large_model_info,
                                "context_tokens": context_tokens,
                                "context_window_size": context_window_size,
                            },
                        ),
                        callback,
                    )
                try:
                    stage_event = await asyncio.wait_for(stage_queue.get(), timeout=0.2)
                    formatted = self._format_scheduler_event(stage_event)
                    if formatted is None:
                        continue  # 空内容轮次，跳过展示
                    # Phase 4.b：审批/提问登记进待办表并推整快照（刷新后仍可作答）
                    try:
                        from modules.thinking import pending_requests as _pending
                        _pending.register_from_stage_event(session_id, formatted)
                    except Exception as e:
                        # 卡片登记失败 → 前端无按钮、用户无法作答；必须告警留痕（§133-5）
                        logger.warning(f"[Pending] 登记可应答请求失败 (非致命): {e}", exc_info=True)
                    # ── 连续同角色广播合并：同一 identity 连续输出时，去掉重复标签 ──
                    _cur_identity = (formatted.get("data") or {}).get("identity_name", "")
                    _cur_tier = (formatted.get("data") or {}).get("dialog_tier", "")
                    _cur_sender_key = _cur_identity or _cur_tier
                    if _cur_sender_key and _cur_sender_key == _last_bc_identity:
                        # 连续同角色：去掉 content 中的标签前缀（🧠 [总指挥] 等）
                        import re as _re
                        formatted["content"] = _re.sub(
                            r'^[🧠📊🔧👤]\s*\[[^\]]+\](?:\s*\[[^\]]+\])?\s*',
                            '', formatted["content"])
                    if _cur_sender_key:
                        _last_bc_identity = _cur_sender_key
                    # 会话执行图谱：记录"谁呼唤谁 / 谁回复谁"（model_comm 发言，用户输入不记录）
                    try:
                        _d = formatted.get("data") or {}
                        if _d.get("event_type") == "model_comm" and _d.get("dialog_tier") != "user":
                            import time as _time
                            _payload = _d.get("payload") or {}
                            _raw = _payload.get("content")
                            _meta = _raw.get("metadata", {}) if isinstance(_raw, dict) else {}
                            from modules.thinking.session_graph import get_session_graph_store
                            get_session_graph_store().record(
                                session_id,
                                model_id=_d.get("model_id", ""),
                                identity_name=_d.get("identity_name", ""),
                                tier=_d.get("dialog_tier", ""),
                                return_to_model_id=_meta.get("return_to_model_id", ""),
                                entry_type=_raw.get("entry_type", "") if isinstance(_raw, dict) else "",
                                content=formatted.get("content", ""),
                                ts=_time.time(),
                            )
                    except Exception as _swallowed_err:
                        logger.debug(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}")
                    event_role = formatted["data"].get("dialog_tier", "thinking")
                    # 安全审查/审批/提问是瞬态交互事件，持久化用独立 tier='security'，
                    # 前端恢复时识别并跳过（不折叠进大模型思考区，避免审批文本污染历史思考）
                    if formatted["data"].get("event_type") == "security":
                        event_role = "security"
                    # 累积过程流文本（连续思考 + 调度语言），供本轮结束持久化。
                    # 跳过"response"最终回复广播（同一文本已作为主管/专家气泡展示，避免重复打印）
                    _fcontent = (formatted.get("content") or "").strip()
                    _inject_entry_type = ""
                    try:
                        _payload_content = (formatted.get("data") or {}).get("payload", {}).get("content") or {}
                        if isinstance(_payload_content, dict):
                            _inject_entry_type = _payload_content.get("entry_type", "")
                    except Exception as _swallowed_err:
                        logger.debug(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}")
                    if _fcontent and _inject_entry_type != "response":
                        async with self._lock:
                            _proc = self.sessions.setdefault(session_id, {}).setdefault("_process_flow", [])
                            if not _proc or _proc[-1] != _fcontent:
                                _proc.append(_fcontent)
                    # 持久化思考/对话步骤（role=thought），切换会话后仍能恢复展示
                    # 只写 DB、不进内存 messages，避免污染 AI 上下文（见 _persist_thought）
                    try:
                        await self._persist_thought(
                            session_id, formatted["content"], tier=event_role,
                            identity_name=formatted.get("data", {}).get("identity_name", ""),
                            entry_type=_inject_entry_type,
                        )
                    except Exception as _swallowed_err:
                        logger.debug(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}")
                    await self._emit(
                        session_id,
                        _build_event(
                            session_id=session_id,
                            msg_type="thinking",
                            event="thinking_step",
                            content=formatted["content"],
                            role=event_role,
                            data=formatted["data"],
                        ),
                        callback,
                    )
                    streamed_stage_count += 1
                except asyncio.TimeoutError:
                    continue

            try:
                result = await scheduler_task
            except asyncio.CancelledError:
                # 用户通过 stop 取消了任务 — 读取已保存的部分输出
                partial_response = ""
                try:
                    from modules.thinking.core.model_runner import _runner_managers, _runner_managers_lock
                    with _runner_managers_lock:
                        rm = _runner_managers.get(session_id)
                    if rm and rm.blackboard:
                        partial_response = rm.blackboard.final_response or ""
                except Exception as e:
                    logger.debug("获取取消后的部分响应失败: %s", e)

                if not partial_response:
                    # 竞态兜底：runner manager 可能在取消时已被 remove_runner_manager() 移除，
                    # 此时内存黑板读不到；从最近落库的黑板快照里捞回中断残稿，
                    # 避免出现“思考被中断但一条回复都没有”的情况。
                    try:
                        from modules.database.blackboard_repo import load_latest_blackboard
                        snap = load_latest_blackboard(session_id) or {}
                        candidate = str(snap.get("final_response") or "")
                        if candidate.startswith("[思考被中断"):
                            partial_response = candidate
                            logger.info(
                                f"[api_stream] 从黑板快照恢复中断残稿 ({len(candidate)} 字符): "
                                f"session={session_id[:8]}"
                            )
                    except Exception as e:
                        logger.debug(f"读取中断残稿失败: {e}")

                if partial_response:
                    try:
                        await self._append_message(
                            session_id, "assistant", partial_response,
                            identity_name=_resolve_active_identity_name(),
                        )
                    except Exception as _swallowed_err:
                        logger.debug(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}")
                    await self._emit(
                        session_id,
                        _build_event(
                            session_id=session_id,
                            msg_type="message",
                            event="assistant_message",
                            content=partial_response,
                            role="large",
                            data={"identity_name": _resolve_active_identity_name()},
                        ),
                        callback,
                    )
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="done",
                        event="stopped",
                        content="思考已停止（已保存部分输出）",
                        role="system",
                    ),
                    callback,
                )
                return "stopped"

            module_results = result.get("module_results", [])
            emitted_thinking = streamed_stage_count > 0

            if not emitted_thinking:
                for mr in module_results:
                    module_name = mr.get("module", "unknown")
                    success = bool(mr.get("success", False))

                    await self._emit(
                        session_id,
                        _build_event(
                            session_id=session_id,
                            msg_type="status",
                            event="module_result",
                            content=f"模块 {module_name} {'成功' if success else '失败'}",
                            role="system",
                            data={
                                "module": module_name,
                                "success": success,
                                "latency_ms": mr.get("latency_ms", 0),
                                "error": mr.get("error", ""),
                            },
                        ),
                        callback,
                    )

                    out = mr.get("output")
                    if module_name == "thinking" and success and isinstance(out, dict):
                        for step in out.get("thinking_history", []):
                            step_type = step.get("type", "thinking")
                            step_content = step.get("content", "")
                            model = step.get("model", "")
                            if not step_content:
                                continue

                            emitted_thinking = True
                            await self._emit(
                                session_id,
                                _build_event(
                                    session_id=session_id,
                                    msg_type="thinking",
                                    event="thinking_step",
                                    content=step_content,
                                    role="thinking",
                                    data={
                                        "step_type": step_type,
                                        "model": model,
                                        "tool_name": step.get("tool_name", ""),
                                        "tool_params": step.get("tool_params", {}),
                                        "tool_result": str(step.get("tool_result", ""))[:400],
                                    },
                                ),
                                callback,
                            )

            probe_signals = result.get("decisions", {}).get("probe_signals", [])
            for signal in probe_signals:
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="thinking",
                        event="probe_signal",
                        content=str(signal.get("signal", "")),
                        role="probe",
                        data=signal,
                    ),
                    callback,
                )

            final_response = result.get("response", "")

            import re
            output_mode_match = re.search(r'【输出模式】(\w+)', final_response)
            output_mode = output_mode_match.group(1) if output_mode_match else "output"

            if output_mode_match:
                final_response = final_response[:output_mode_match.start()].strip()

            if not emitted_thinking:
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="thinking",
                        event="thinking_step",
                        content="调度链执行完成，准备输出最终结果",
                        role="thinking",
                    ),
                    callback,
                )

            # 身份名取「本轮发言当时」激活的人设，避免切人设后历史头像/名字被统一改掉
            large_identity = _resolve_active_identity_name()
            await self._append_message(
                session_id, "assistant", final_response,
                identity_name=large_identity,
            )
            # 获取刚保存的 assistant 消息 ID（前端删除/修改需要）
            assistant_msg_id = ""
            async with self._lock:
                msgs = self.sessions.get(session_id, {}).get("messages", [])
                if msgs and msgs[-1].get("id"):
                    assistant_msg_id = msgs[-1]["id"]

            if output_mode == "output":
                # 附带本轮思考元数据（内心独白 + 事件记忆），供前端回复下方展开栏展示
                meta = {"inner_monologue": "", "event_memory": "", "conversation_history": ""}
                try:
                    from modules.thinking.probes.probe_tools import _session_guidance
                    g = _session_guidance.get((model_id, session_id), {})
                    meta["inner_monologue"] = g.get("inner_thoughts", "") or ""
                except Exception as _swallowed_err:
                    logger.debug(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}")
                try:
                    from modules.thinking.core.model_runner import _session_memory_context
                    meta["event_memory"] = _session_memory_context.get(session_id, "") or ""
                except Exception as _swallowed_err:
                    logger.debug(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}")
                try:
                    # 附加上一轮实际注入 AI 的【对话历史】原文（前端直接展示，保证一致）
                    from modules.thinking.multi_model_orchestrator import _session_dialog_history, _session_dialog_history_lock
                    with _session_dialog_history_lock:
                        meta["conversation_history"] = _session_dialog_history.get(session_id, "") or ""
                except Exception as _swallowed_err:
                    logger.debug(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}")
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="message",
                        event="assistant_message",
                        content=final_response,
                        role="main",
                        data={"trace_id": result.get("trace_id", ""), "output_mode": output_mode,
                              "message_id": assistant_msg_id, "meta": meta,
                              "identity_name": large_identity},
                    ),
                    callback,
                )
            else:
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="thinking",
                        event="silent_thinking",
                        content="模型选择静默思考，不输出给用户",
                        role="thinking",
                        data={"output_mode": output_mode},
                    ),
                    callback,
                )

            # 提取副会话数据（供前端和批量输出使用）
            sub_sessions = []
            for mr in result.get("module_results", []):
                output = mr.get("output", {})
                if isinstance(output, dict) and "sub_sessions" in output:
                    sub_sessions = output["sub_sessions"]
                    break

            # 持久化本轮过程流（连续思考 + 调度语言 + 模型状态快照），供会话恢复
            try:
                proc_flow = "\n".join(
                    self.sessions.get(session_id, {}).get("_process_flow", []) or []
                )
                proc_snapshot = self._collect_process_snapshot(session_id)
                if proc_flow or proc_snapshot:
                    await self._persist_process(session_id, proc_flow, proc_snapshot)
                self.sessions.setdefault(session_id, {})["_process_flow"] = []
            except Exception as e:
                logger.debug(f"[Process] 持久化过程流失败: {e}")

            # Phase 4：模型状态 + 上下文占用作为整值快照推送（刷新/重连一次读回）
            try:
                from modules.thinking import projections
                projections.emit_runner_state(session_id)
            except Exception as e:
                logger.debug(f"[Projection] 发射模型状态失败 (非致命): {e}")

            await self._emit(
                session_id,
                _build_event(
                    session_id=session_id,
                    msg_type="done",
                    event="done",
                    content="处理完成",
                    role="system",
                    data={
                        "elapsed_ms": result.get("elapsed_ms", 0),
                        "active_modules": result.get("active_modules", []),
                        "focus": result.get("focus", ""),
                        "trace_id": result.get("trace_id", ""),
                        "phase": "done",
                        "sub_sessions": sub_sessions,
                    },
                ),
                callback,
            )

            # 记忆提取已改为按 owner 消息数阈值触发（_append_message 落库时累加计数，
            # 达阈值后调 maybe_extract_memory），不再在整轮结束后无条件提取。

            return final_response

        except Exception as e:
            logger.error(f"思考流程失败: {e}")
            await self._emit(
                session_id,
                _build_event(
                    session_id=session_id,
                    msg_type="error",
                    event="error",
                    content="思考处理过程中出现内部错误",
                    role="system",
                    data={
                        "phase": "error",
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                    },
                ),
                callback,
            )
            return ""
        finally:
            try:
                from modules.thinking.communication import get_message_bus
                # 只清本会话的 emitter，别用全局 None（会清掉其它并行会话的注册）
                get_message_bus().set_event_emitter(None, session_id=session_id)
            except Exception as e:
                logger.debug(f"[消息总线] 清理事件发射器失败 (非致命): {e}")
            try:
                # 同步注销本会话的安全事件回调，防止已结束会话继续接收交互事件
                from infra.security_gate import unset_security_event_callback
                unset_security_event_callback(session_id)
            except Exception as e:
                logger.debug(f"[安全门控] 清理事件回调失败 (非致命): {e}")
            # 会话执行图谱持久化到会话 metadata（重启后可恢复）
            try:
                from modules.thinking.session_graph import get_session_graph_store
                from modules.database.session_repo import get_session_repo
                snap = get_session_graph_store().snapshot(session_id)
                get_session_repo().set_session_metadata(session_id, {"session_graph": snap})
            except Exception as _swallowed_err:
                logger.debug(f"[think] ignored Exception: {_swallowed_err}")
            await self._set_processing(session_id, False)

# @link:block FnModulesThinkingApiStreamMaybeExtractMemory_98df75 = Structure
    async def maybe_extract_memory(self, session_id: str):
        """兼容入口：委托给共享的阈值提炼模块（见 modules/memory/threshold_extract）。"""
        from modules.memory.threshold_extract import check_and_extract
        await check_and_extract(session_id)

# @link:block FnModulesThinkingApiStreamPostTaskExtraction_33374b = Structure
    async def _post_task_extraction(
        self, session_id: str, user_input: str, final_response: str, owner_id: str = None
    ):
        """兼容旧签名：直接对传入内容做一次总结（不再自动触发，供显式调用/测试用）。

        旧的每轮自动触发已移除，改为消息落库时按 owner 累计到阈值再触发。
        保留此方法以免外部显式调用断裂；owner_id 缺省时归为 large。
        """
        from modules.memory.threshold_extract import _summarize
        parts = []
        if user_input:
            parts.append(f"user: {user_input}")
        if final_response:
            parts.append(f"{owner_id or 'large::large_primary'}: {final_response}")
        text = "\n".join(parts)
        # 兼容旧行为：传入内容过短时回退到会话最近消息（旧方法 is_sub_runner=False 分支）
        if len(text.strip()) < 50:
            session = self.sessions.get(session_id, {})
            recent = session.get("messages", [])[-20:]
            parts = [
                f"{m.get('role', '')}: {m.get('content', '')}"
                for m in recent if m.get("content")
            ]
            text = "\n".join(parts)
        if len(text.strip()) < 50:
            return
        await _summarize(session_id, text, owner_id or "large::large_primary")

    # 兼容旧的模块级 helper 调用（见 model_runner 已不再使用，保留避免外部导入断裂）

# @link:block FnModulesThinkingApiStreamGetContext_e4845e = Structure
    def get_context(self, session_id: str) -> List[Dict[str, Any]]:
        """获取会话真实对话（DB 为唯一真源，内存仅兜底）

        与前端 get_session_messages 同源（都读 DB），保证：
        - 前端展示的对话过程 与 注入模型的对话历史 数据来源一致；
        - 重连/切会话不会因内存裁剪状态不同而产生上下文跳变。
        过滤思考步骤（thought/process/mental）——只写 DB 供前端展示，不进模型上下文。
        """
        dialog = self._load_dialog_from_db(session_id)
        if dialog:
            return dialog
        # 兜底：DB 无记录（保存失败的极端场景）时用内存消息，避免切回会话内容丢失
        mem = self.sessions.get(session_id, {}).get("messages", [])
        return [m for m in mem if m.get("role") not in _NON_DIALOG_ROLES]

# @link:block FnModulesThinkingApiStreamGetStatus_f08984 = Structure
    def get_status(self) -> Dict[str, Any]:
        running_sessions = sum(1 for s in self.sessions.values() if s.get("running"))
        return {
            "running": self._running,
            "sessions": len(self.sessions),
            "running_sessions": running_sessions,
        }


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
    except Exception as _swallowed_err:
        logger.debug(f"[initialize_system] ignored Exception: {_swallowed_err}")
    return get_thinking_system()


# @link:block FnModulesThinkingApiStreamPostTaskExtractionHelper_edde14 = Structure
async def _post_task_extraction_helper(
    session_id: str, user_input: str, final_response: str, owner_id: str
):
    """兼容旧调用：直接对传入内容总结一次（不再自动触发）。"""
    system = get_thinking_system()
    await system._post_task_extraction(
        session_id=session_id, user_input=user_input,
        final_response=final_response, owner_id=owner_id,
    )


# @link:block FnModulesThinkingApiStreamCreateSession_a908a8 = Structure
@router.post("/session")
async def create_session():
    """创建流式会话"""
    system = get_thinking_system()
    session_id = await system.create_session()
    return {"success": True, "data": {"session_id": session_id}}


# @link:block FnModulesThinkingApiStreamSafeThink_6504b4 = Structure
async def _safe_think(system, session_id: str, user_input: str, callback=None) -> None:
    """包一层 think 调用：调度抛异常时也保存一条错误回复，保证会话历史有记录。

    think 任务通过 asyncio.create_task 独立于 WebSocket/SSE 连接运行，
    连接断开不影响处理；此处兜底异常，避免"思考失败但会话无任何记录"。
    """
    try:
        await system.think(session_id, user_input, callback=callback)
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
        except Exception as _swallowed_err:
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
        logger.debug(f"[{tag}] 清理待审批失败 (非致命): {e}")
    try:
        from modules.thinking.core.model_runner import reject_session_user_responses
        reject_session_user_responses(session_id)
    except Exception as e:
        logger.debug(f"[{tag}] 清理待交互失败 (非致命): {e}")
    try:
        from modules.thinking import pending_requests as _pending
        _pending.clear(session_id)
    except Exception as e:
        logger.debug(f"[{tag}] 清理待办失败 (非致命): {e}")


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
async def websocket_chat(websocket: WebSocket, session_id: str):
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

    await connection_manager.send_json(
        session_id,
        _build_event(
            session_id=session_id,
            msg_type="ack",
            event="session_ready",
            content="WebSocket 会话已建立",
            role="system",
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

            msg_type = msg_data.get("type", "input")

            if msg_type == "input":
                user_content = msg_data.get("content", "")
                attachments = msg_data.get("attachments") or []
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
                            )
                            from config.settings import settings
                            # 直连模式：图片直接附给大模型（不调独立视觉模型）
                            # 同时检查模型层的 ENABLE_IMAGE 开关
                            image_mode = str(getattr(settings, "CHAT_IMAGE_MODE", "describe") or "describe").lower()
                            enable_image = getattr(settings, "LARGE_MODEL_ENABLE_IMAGE", True)
                            if image_mode == "direct" and enable_image:
                                att_images = extract_images(attachments)
                                att_text = await summarize_attachments(attachments)
                            elif not enable_image:
                                # 图片功能被关闭，跳过所有图片处理
                                att_images = []
                                att_text = await summarize_attachments([a for a in attachments if not getattr(a, "is_image", False)]) if attachments else ""
                            else:
                                att_images = []
                                att_text = await parse_attachments(attachments)
                            if att_text:
                                user_content = (user_content + "\n\n" + att_text) if user_content else att_text
                        except Exception as e:
                            logger.warning(f"附件解析失败: {e}")
                            att_images = []
                    else:
                        att_images = []
                    # 执行模式禁止经 WS 注入（无鉴权旁路会绕过 PUT /config 的认证）。
                    # 模式切换必须走 PUT /config/EXECUTION_MODE（CLI 的 _set_execution_mode 已按此实现）。

                    # 当前回合图片（直连多模态）：透传给本轮大模型请求
                    from modules.thinking.turn_images import set_turn_images
                    set_turn_images(att_images or None)

                    if msg_data.get("web_search") and user_content:
                        await _augment_agent_web_search(session_id, user_content)

# @link:block FnModulesThinkingApiStreamRunTurn_b79704 = Structure
                    async def _run_turn():
                        try:
                            await _safe_think(system, session_id, user_content)
                        finally:
                            try:
                                from modules.thinking.core.model_runner import _session_extra_context
                                _session_extra_context.pop(session_id, None)
                            except Exception:
                                pass

                    asyncio.create_task(_run_turn())

            elif msg_type == "stop":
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
                # 断线/刷新后增量补偿：前端发送 last_seq，服务端补发缺失事件。
                # 持久事件以事件表为准（跨进程重启有效），瞬态事件（progress 等）
                # 只在环形缓冲里，两者按 seq 合并去重。
                last_seq = int(msg_data.get("last_seq", 0) or 0)
                merged: Dict[int, Dict[str, Any]] = {}
                try:
                    from modules.database.session_events import get_session_event_repo
                    for ev in get_session_event_repo().list_events(
                            session_id, after_seq=last_seq, limit=1000):
                        merged[int(ev.get("_seq", 0) or 0)] = ev
                except Exception as e:
                    logger.debug(f"[EventLog] 读取待补发事件失败 (非致命): {e}")
                buf = _event_buffers.get(session_id)
                if buf:
                    for ev in buf:
                        seq = int(ev.get("_seq", 0) or 0)
                        if seq > last_seq:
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
                        data={"last_seq": missed[-1].get("_seq", last_seq) if missed else last_seq},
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
                if request_id:
                    try:
                        from infra.security_gate import get_tool_security_gate_cls as _get_gate_cls
                        ToolSecurityGate = _get_gate_cls()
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


# @link:block FnModulesThinkingApiStreamStreamSse_1163ca = Structure
async def _stream_sse(session_id: str, question: str):
    queue: asyncio.Queue = asyncio.Queue()

# @link:block FnModulesThinkingApiStreamCallback_044d3d = Structure
    async def callback(event: Dict[str, Any]):
        await queue.put(event)

    system = get_thinking_system()
    await system.start(session_id)

    # 工具调用、流式正文、投影、可应答帧不经 `callback` —— model_runner._push_* /
    # projections / pending_requests 都直接投给 connection_manager。把自己注册成
    # 一个流订阅者，SSE 才能和 WebSocket 看到同样的东西（否则只有调度事件）。
    stream_queue = connection_manager.subscribe_stream(session_id)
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

    task = asyncio.create_task(_safe_think(system, session_id, question, callback=callback))

    try:
        while True:
            if task.done() and queue.empty() and stream_queue.empty():
                break
            event = None
            try:
                event = queue.get_nowait()              # 调度事件优先，保序
            except asyncio.QueueEmpty:
                try:
                    event = stream_queue.get_nowait()   # 工具/流式/投影/待办
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.05)
                    continue
            if any(e is event for e in seen):
                continue
            seen.append(event)
            yield {
                "event": event.get("event", event.get("type", "message")),
                "data": json.dumps(event, ensure_ascii=False),
            }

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
            except Exception as e:
                logger.debug(f"[SSE] 重置处理中状态失败 (非致命): {e}")


# @link:block FnModulesThinkingApiStreamSseSessionGet_4068ef = Structure
@router.get("/sse/{session_id}")
async def sse_session_get(session_id: str, question: str = ""):
    """SSE 流式响应（GET）"""
    if not question:
        raise AppError(ErrorCode.BAD_REQUEST, "question 不能为空")
    return EventSourceResponse(_stream_sse(session_id, question))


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
    if repo:
        try:
            repo.delete_session(session_id)
        except Exception as e:
            logger.debug(f"[SessionRepo] 删除会话失败: {e}")
    # 事件日志随会话一起删除（否则重建同名会话会读到旧轨迹）
    try:
        from modules.database.session_events import get_session_event_repo
        get_session_event_repo().clear(session_id)
    except Exception as e:
        logger.debug(f"[EventLog] 清理会话事件失败: {e}")
    _event_buffers.pop(session_id, None)
    _event_seq.pop(session_id, None)
    # 关键修复：清理跨模块的进程内存缓存，防止重新打开/请求时仍加载旧数据
    try:
        from modules.thinking.model_runner import (
            _session_memory_context, _resume_context, _session_extra_context,
        )
        _session_memory_context.pop(session_id, None)
        _session_extra_context.pop(session_id, None)
        if isinstance(_resume_context, dict):
            _resume_context.pop(session_id, None)
    except Exception as _swallowed_err:
        logger.debug(f"[close_session] ignored Exception: {_swallowed_err}")
    return {"success": True, "data": {"message": "会话已删除"}}


# @link:block FnModulesThinkingApiStreamUpdateSessionTitle_ccc92e = Structure
@router.put("/session/{session_id}/title")
async def update_session_title(session_id: str, body: dict = None):
    """重命名会话标题"""
    title = ((body or {}).get("title") or "").strip()
    if not title:
        raise AppError(ErrorCode.BAD_REQUEST, "标题不能为空")
    system = get_thinking_system()
    repo = system._get_session_repo()
    if repo:
        try:
            repo.set_session_title(session_id, title[:200])
        except Exception as e:
            logger.debug(f"[SessionRepo] 设置标题失败: {e}")
    return {"success": True, "data": {"message": "标题已更新", "title": title[:200]}}


# @link:block FnModulesThinkingApiStreamDeleteMessage_c2ccfb = Structure
@router.delete("/sessions/{session_id}/messages/{message_id}")
async def delete_message(session_id: str, message_id: str):
    """删除单条消息（同步更新数据库与 AI 上下文）"""
    system = get_thinking_system()
    # 先从内存（AI 可见上下文）移除
    async with system._lock:
        msgs = system.sessions.get(session_id, {}).get("messages", [])
        len(msgs)
        system.sessions[session_id]["messages"] = [
            m for m in msgs if m.get("id") != message_id
        ]
    # 再从数据库删除（AI 消息联动删除同轮思考过程，防止思考步骤累积）
    repo = system._get_session_repo()
    if repo:
        try:
            repo.delete_message(session_id, message_id, include_thoughts=True)
        except Exception as e:
            logger.debug(f"[SessionRepo] 删除消息失败: {e}")
    return {
        "success": True,
        "data": {"message": "消息已删除", "removed": True},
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
    if repo:
        try:
            repo.update_message(session_id, message_id, content)
        except Exception as e:
            logger.debug(f"[SessionRepo] 更新消息失败: {e}")
    return {
        "success": True,
        "data": {"message": "消息已更新", "content": content},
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
        except Exception as e:
            logger.debug(f"[SessionRepo] 清理空会话失败: {e}")
        try:
            db_sessions = repo.get_all_sessions(limit=50)
        except Exception as e:
            logger.debug(f"[SessionRepo] 查询会话失败: {e}")

    for s in db_sessions:
        s["is_live"] = s["session_id"] in live_ids

    return {"success": True, "data": db_sessions}


# @link:block FnModulesThinkingApiStreamGetSessionMessages_25b536 = Structure
@router.get("/sessions/{session_id}/messages")
async def get_session_messages(session_id: str, limit: int = 100, before_id: str = None):
    """获取会话历史消息（DB 优先，内存兜底保证切换会话不丢）

    before_id 用于上滑分页：只返回严格早于该消息的一页；此时不再回退内存尾部，
    否则会把「最新消息」当成「更早历史」重复返回。
    """
    repo = get_thinking_system()._get_session_repo()
    if not repo:
        return {"success": True, "data": []}
    try:
        messages = repo.get_messages(session_id, limit=limit, before_id=before_id)
        if messages or before_id:
            return {"success": True, "data": messages}
    except Exception as e:
        logger.debug(f"[SessionRepo] 读取消息失败，尝试内存兜底: {e}")
    # 兜底：DB 无记录（保存失败的极端场景）时用后端内存消息，避免切回会话内容丢失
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
        return {"success": True, "data": data}
    except Exception:
        return {"success": True, "data": []}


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
        last_seq = max(repo.last_seq(session_id), events[-1]["_seq"] if events else 0)
        return {"success": True, "data": {"events": events, "last_seq": last_seq}}
    except Exception as e:
        logger.debug(f"[EventLog] 读取会话事件失败: {e}")
        return {"success": True, "data": {"events": [], "last_seq": 0}}


# @link:block FnModulesThinkingApiStreamStopThinking_091e0f = Structure
@router.post("/stop")
async def stop_thinking(body: dict = None, session_id: str = ""):
    """停止当前思考（HTTP 入口，内部转发到 WebSocket stop）"""
    session_id = session_id or (body or {}).get("session_id", "")
    system = get_thinking_system()
    if session_id:
        await system.stop(session_id)
    else:
        # 停止所有活跃会话
        async with system._lock:
            for sid in list(system.sessions.keys()):
                await system.stop(sid)
    return {"success": True, "data": {"message": "已发送停止信号"}}
