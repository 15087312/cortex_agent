"""
StreamThinkingSystem — 会话级流式思考编排引擎（从 api_stream.py 拆出）

通过延迟绑定 api_stream 模块的薄代理调用事件构建/记录与连接管理器，
确保测试对 api_stream.* 的 monkeypatch 保持 100% 兼容。
"""
import asyncio
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional
from sqlalchemy.exc import SQLAlchemyError

from utils.logger import setup_logger

logger = setup_logger("api_stream")

_NON_DIALOG_ROLES = frozenset({"thought", "process", "mental"})


def _api_stream_mod():
    import modules.thinking.api_stream as _mod

    return _mod


def _cm():
    return _api_stream_mod().connection_manager


def _build_event(*args, **kwargs):
    return _api_stream_mod()._build_event(*args, **kwargs)


def _record_event(*args, **kwargs):
    return _api_stream_mod()._record_event(*args, **kwargs)


def _resolve_identity_name(*args, **kwargs):
    return _api_stream_mod()._resolve_identity_name(*args, **kwargs)


def _resolve_active_identity_name(*args, **kwargs):
    return _api_stream_mod()._resolve_active_identity_name(*args, **kwargs)


def _resolve_context_window(*args, **kwargs):
    return _api_stream_mod()._resolve_context_window(*args, **kwargs)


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
        try:
            from modules.thinking.core.workflow_orchestration import reconcile_suspended_checkpoints
            reconcile_suspended_checkpoints()
        except Exception as exc:
            logger.debug("[StreamThinkingSystem] 启动期挂起检查点对账跳过: %s", exc)

# @link:block FnModulesThinkingApiStreamGetSessionRepo_f959ad = Structure
    def _get_session_repo(self):
        # getattr 兜底：部分构造路径（如单测直接实例化）未初始化该属性，
        # 直接访问 self._session_repo 会抛 AttributeError
        if getattr(self, "_session_repo", None) is None:
            try:
                from modules.database.session_repo import get_session_repo
                self._session_repo = get_session_repo()
            except (SQLAlchemyError, ImportError, OSError, RuntimeError) as e:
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
            except (SQLAlchemyError, OSError, RuntimeError) as e:
                logger.debug(f"[SessionRepo] 创建会话记录失败: {e}")

        # SessionLifecycle 由 orchestrator 内部创建，无需提前创建

    async def _preload_session_memories(self, session_id: str):
        """兼容保留（不再在 start() 中空转 create_task）。"""
        return None

# @link:block FnModulesThinkingApiStreamStop_88e990 = Structure
    async def stop(self, session_id: str = "", run_id: str = "") -> bool:
        if run_id and not session_id:
            return False
        if session_id:
            try:
                from modules.thinking.risk.rounds import get_active_risk_run_registry
                stopped = get_active_risk_run_registry().stop(session_id, run_id=run_id or None)
                if run_id:
                    # 注册表已原子取消精确匹配的任务，不能再按 session 取消后来者。
                    return stopped
            except (ImportError, RuntimeError) as exc:
                logger.warning("[stop] Risk 停止检查失败: %s", exc)
                if run_id:
                    return False
        async with self._lock:
            if session_id:
                if session_id in self.sessions:
                    self.sessions[session_id]["running"] = False
                    # 取消正在运行的调度任务
                    task = self.sessions[session_id].get("scheduler_task")
                    if task and not task.done():
                        task.cancel()
                    # 生命周期：会话停止即清引导文本（下一轮由编排器重新注入），
                    # 避免未走 close_session 的会话残留跨会话串台。
                    try:
                        from modules.thinking.probes.probe_tools import clear_session_guidance
                        clear_session_guidance(session_id=session_id)
                    except Exception as e:
                        logger.warning(f"[stop] 引导文本清理失败: {e}")
            else:
                self._running = False
        return True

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
                # 记忆抽取已统一改为「回合结束（全部模型停止且总指挥输出最终答案）」触发，
                # 避免中间消息或子模型发言提前触发总结。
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
        except (SQLAlchemyError, OSError, RuntimeError) as e:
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
        except (SQLAlchemyError, OSError, RuntimeError) as e:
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
            await _cm().send_json(session_id, envelope)
        except (RuntimeError, OSError, ValueError, TypeError) as e:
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
            except (TypeError, ValueError, KeyError, AttributeError, IndexError) as _swallowed_err:
                logger.warning(f"[_format_scheduler_event] ignored Exception: {_swallowed_err}", exc_info=True)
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
                except (TypeError, ValueError, RuntimeError) as _exc:
                    logger.warning("[_inject_user_interjection] 获取主角色邮箱地址失败，回退默认: %s", _exc)
            msg = Message(
                msg_type=MessageType.SYSTEM,
                sender="user",
                recipient=recipient,
                content={"action": "user_input", "content": user_input},
            )
            await get_message_bus().send(msg)
            logger.info(
                f"[api_stream] 用户插话已注入大模型 runner {large_id} (addr={recipient}, len={len(user_input)})"
            )
            return True
        except Exception as e:
            logger.debug(f"[api_stream] 用户插话注入失败: {e}")
            return False

# @link:block FnModulesThinkingApiStreamThink_56d75f = Structure
    async def _try_acquire_session(self, session_id: str) -> bool:
        """原子 check-and-set processing 标志，消除并发 think() 的 TOCTOU 竞态。"""
        async with self._lock:
            sess = self.sessions.get(session_id)
            if sess is not None and not sess.get("processing", False):
                sess["processing"] = True
                sess["started_at"] = time.time()
                return True
        return False

    async def _handle_busy_interjection(
        self,
        session_id: str,
        user_input: str,
        callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        authored_text: Optional[str] = None,
    ) -> None:
        """busy 状态：保存用户消息并尝试将插话注入活跃大模型 runner。"""
        busy_msg_id = ""
        try:
            busy_msg_id = await self._append_message(session_id, "user", user_input)
        except (SQLAlchemyError, OSError, RuntimeError) as _swallowed_err:
            logger.warning(f"[think] ignored Exception: {_swallowed_err}", exc_info=True)
        from modules.memory.state_tool import ingest_user_turn
        await ingest_user_turn(self._get_session_repo(), session_id, busy_msg_id, user_input, authored_text=authored_text)
        interjected = False
        try:
            from modules.thinking.risk.rounds import get_active_risk_run_registry
            active_risk = get_active_risk_run_registry().get(session_id)
            if active_risk is not None and not active_risk.cancel_event.is_set():
                interjected = active_risk.enqueue_interjection(busy_msg_id, user_input)
        except Exception as _re:
            logger.debug(f"[think] Risk 插话投递跳过: {_re}")
        if not interjected:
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

    def _collect_runner_progress(
        self,
        session_id: str,
        last_ctx_tokens: int,
        last_ctx_window: int,
    ) -> tuple:
        """收集活跃大模型/主管/专家进度与上下文窗口占用（避免覆盖外层 model_id）。"""
        active_experts: List[Dict[str, Any]] = []
        active_supervisors: List[Dict[str, Any]] = []
        large_model_info: Dict[str, Any] = {}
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
                    runner_model_id = runner_info.get("model_id", "")
                    common_info = {
                        "name": name,
                        "role": role,
                        "model_id": runner_model_id,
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
                    if tier == "large":
                        _win = runner_info.get("context_window_size", 0) or 0
                        if _win:
                            last_ctx_window = _win
                        if running:
                            _tok = runner_info.get("context_tokens", 0) or 0
                            if _tok:
                                last_ctx_tokens = _tok
                            context_tokens = last_ctx_tokens
                            context_window_size = last_ctx_window
                        common_info["active_skill"] = runner_info.get("active_skill", "")
                        large_model_info = common_info
                    elif tier == "supervisor" and running:
                        common_info["supervisor"] = runner_info.get("supervisor", "")
                        active_supervisors.append(common_info)
                    elif tier == "expert" and running:
                        common_info["supervisor"] = runner_info.get("supervisor", "")
                        active_experts.append(common_info)
        except Exception as e:
            logger.debug(f"[活跃专家] 收集状态失败 (非致命): {e}")
        return (
            active_experts,
            active_supervisors,
            large_model_info,
            context_tokens,
            context_window_size,
            last_ctx_tokens,
            last_ctx_window,
        )

    async def _process_stage_event(
        self,
        session_id: str,
        stage_event: Dict[str, Any],
        last_bc_identity: Optional[str],
        callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    ) -> tuple:
        """格式化单条调度事件，登记待办、合并连续标签、记录图谱、落库思考并推送前端。"""
        formatted = self._format_scheduler_event(stage_event)
        if formatted is None:
            return False, last_bc_identity
        try:
            from modules.thinking import pending_requests as _pending
            _pending.register_from_stage_event(session_id, formatted)
        except Exception as e:
            logger.warning(f"[Pending] 登记可应答请求失败 (非致命): {e}", exc_info=True)

        fmt_data = formatted.get("data") or {}
        _cur_identity = fmt_data.get("identity_name", "")
        _cur_tier = fmt_data.get("dialog_tier", "")
        _cur_sender_key = _cur_identity or _cur_tier
        if _cur_sender_key and _cur_sender_key == last_bc_identity:
            import re as _re
            formatted["content"] = _re.sub(
                r'^[🧠📊🔧👤]\s*\[[^\]]+\](?:\s*\[[^\]]+\])?\s*',
                '', formatted["content"])
        if _cur_sender_key:
            last_bc_identity = _cur_sender_key

        try:
            if fmt_data.get("event_type") == "model_comm" and fmt_data.get("dialog_tier") != "user":
                _payload = fmt_data.get("payload") or {}
                _raw = _payload.get("content")
                _meta = _raw.get("metadata", {}) if isinstance(_raw, dict) else {}
                from modules.thinking.session_graph import get_session_graph_store
                get_session_graph_store().record(
                    session_id,
                    model_id=fmt_data.get("model_id", ""),
                    identity_name=fmt_data.get("identity_name", ""),
                    tier=fmt_data.get("dialog_tier", ""),
                    return_to_model_id=_meta.get("return_to_model_id", ""),
                    entry_type=_raw.get("entry_type", "") if isinstance(_raw, dict) else "",
                    content=formatted.get("content", ""),
                    ts=time.time(),
                )
        except Exception as _swallowed_err:
            logger.warning(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}", exc_info=True)

        event_role = formatted["data"].get("dialog_tier", "thinking")
        if formatted["data"].get("event_type") == "security":
            event_role = "security"

        _fcontent = (formatted.get("content") or "").strip()
        _inject_entry_type = ""
        try:
            _payload_content = fmt_data.get("payload", {}).get("content") or {}
            if isinstance(_payload_content, dict):
                _inject_entry_type = _payload_content.get("entry_type", "")
        except (TypeError, ValueError, KeyError, AttributeError, IndexError) as _swallowed_err:
            logger.warning(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}", exc_info=True)

        if _fcontent and _inject_entry_type != "response":
            async with self._lock:
                _proc = self.sessions.setdefault(session_id, {}).setdefault("_process_flow", [])
                if not _proc or _proc[-1] != _fcontent:
                    _proc.append(_fcontent)

        try:
            await self._persist_thought(
                session_id, formatted["content"], tier=event_role,
                identity_name=formatted.get("data", {}).get("identity_name", ""),
                entry_type=_inject_entry_type,
            )
        except (SQLAlchemyError, OSError, RuntimeError) as _swallowed_err:
            logger.warning(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}", exc_info=True)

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
        return True, last_bc_identity

    async def _handle_cancelled_think(
        self,
        session_id: str,
        callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    ) -> str:
        """处理调度任务取消：尽量从内存或落库黑板快照恢复中断残稿。"""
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
            except (SQLAlchemyError, OSError, RuntimeError) as _swallowed_err:
                logger.warning(f"[scheduler_event_callback] ignored Exception: {_swallowed_err}", exc_info=True)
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

    async def _emit_fallback_module_results(
        self,
        session_id: str,
        module_results: List[Dict[str, Any]],
        callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    ) -> bool:
        """流式阶段事件为空时，补发模块执行结果与 thinking_history。"""
        emitted_thinking = False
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
                    step_content = step.get("content", "")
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
                                "step_type": step.get("type", "thinking"),
                                "model": step.get("model", ""),
                                "tool_name": step.get("tool_name", ""),
                                "tool_params": step.get("tool_params", {}),
                                "tool_result": str(step.get("tool_result", ""))[:400],
                            },
                        ),
                        callback,
                    )
        return emitted_thinking

    def _build_response_meta(self, session_id: str, model_id: str) -> Dict[str, str]:
        """收集本轮回复附带的元数据（内心独白、事件记忆、对话历史）。"""
        meta = {"inner_monologue": "", "event_memory": "", "conversation_history": ""}
        try:
            from modules.thinking.probes.probe_tools import get_session_guidance
            g = get_session_guidance(model_id, session_id)
            meta["inner_monologue"] = g.get("inner_thoughts", "") or ""
        except Exception as _swallowed_err:
            logger.warning(f"[_build_response_meta] ignored Exception: {_swallowed_err}", exc_info=True)
        try:
            from modules.thinking.core.model_runner import _session_memory_context
            meta["event_memory"] = _session_memory_context.get(session_id, "") or ""
        except Exception as _swallowed_err:
            logger.warning(f"[_build_response_meta] ignored Exception: {_swallowed_err}", exc_info=True)
        try:
            from modules.thinking.multi_model_orchestrator import (
                _session_dialog_history, _session_dialog_history_lock,
            )
            with _session_dialog_history_lock:
                meta["conversation_history"] = _session_dialog_history.get(session_id, "") or ""
        except Exception as _swallowed_err:
            logger.warning(f"[_build_response_meta] ignored Exception: {_swallowed_err}", exc_info=True)
        return meta

    async def _cleanup_think_session(self, session_id: str) -> None:
        """收尾清理：取消孤儿调度任务、解绑回调、持久化执行图谱、重置 processing。"""
        try:
            async with self._lock:
                sess_ref = self.sessions.get(session_id)
                sched_t = sess_ref.pop("scheduler_task", None) if sess_ref else None
            if sched_t is not None and not sched_t.done():
                sched_t.cancel()
        except (asyncio.QueueFull, asyncio.QueueEmpty, asyncio.InvalidStateError, RuntimeError) as _sched_err:
            logger.debug(f"[think] 取消 scheduler_task 失败: {_sched_err}")
        try:
            from modules.thinking.communication import get_message_bus
            get_message_bus().set_event_emitter(None, session_id=session_id)
        except Exception as e:
            logger.warning(f"[消息总线] 清理事件发射器失败，会话回调可能残留 session={session_id}: {e}", exc_info=True)
        try:
            from infra.security_gate import unset_security_event_callback
            unset_security_event_callback(session_id)
        except Exception as e:
            logger.warning(f"[安全门控] 清理事件回调失败，会话可能继续收到交互事件 session={session_id}: {e}", exc_info=True)
        try:
            from modules.thinking.session_graph import get_session_graph_store
            from modules.database.session_repo import get_session_repo
            snap = get_session_graph_store().snapshot(session_id)
            get_session_repo().set_session_metadata(session_id, {"session_graph": snap})
        except (SQLAlchemyError, ImportError, OSError, RuntimeError) as _swallowed_err:
            logger.warning(f"[think] ignored Exception: {_swallowed_err}", exc_info=True)
        await self._set_processing(session_id, False)

    async def think(
            self,
            session_id: str,
            user_input: str,
            callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
            mode: Optional[str] = None,
            client_request_id: str = "",
            risk_spec: Optional[Any] = None,
            risk_caller: Optional[Any] = None,
            risk_repo: Optional[Any] = None,
            risk_recaller: Optional[Any] = None,
            risk_private_repo: Optional[Any] = None,
            risk_decision_fn: Optional[Any] = None,
            risk_autonomous_runner_fn: Optional[Any] = None,
            authored_text: Optional[str] = None,
            prepare_search: Optional[Callable[[str, str], Awaitable[None]]] = None,
    ) -> str:
        """执行真实调度链并按事件流输出"""
        import os as _os
        if risk_spec is not None:
            effective_mode = "risk"
        elif mode:
            effective_mode = str(mode).strip().lower()
        else:
            try:
                from config.settings import settings as _cfg
                raw_mode = _os.environ.get("CORTEX_MODE") or getattr(_cfg, "CORTEX_MODE", "agent") or "agent"
            except (ImportError, TypeError, ValueError, KeyError, AttributeError):
                raw_mode = _os.environ.get("CORTEX_MODE") or "agent"
            effective_mode = str(raw_mode).strip().lower()

        if session_id not in self.sessions:
            await self.start(session_id)

        if not await self._try_acquire_session(session_id):
            await self._handle_busy_interjection(session_id, user_input, callback, authored_text)
            return ""

        # Risk 模式幂等前置：在写入用户消息前先按 client_request_id 检查是否已存在运行记录
        if effective_mode == "risk":
            _req_id = (client_request_id or (getattr(risk_spec, "client_request_id", "") if risk_spec is not None else "")).strip()
            if _req_id:
                try:
                    from modules.database.risk_repo import get_risk_repo
                    _idemp_repo = risk_repo or get_risk_repo()
                    _existing_run = _idemp_repo.get_run_by_client_request(session_id, _req_id)
                except Exception as _idemp_err:
                    logger.debug(f"[think] Risk 幂等预检跳过: {_idemp_err}")
                    _existing_run = None
                if _existing_run is not None:
                    _final_text = str(_existing_run.get("final_response") or "")
                    _ex_run_id = str(_existing_run.get("run_id") or "")
                    _ex_user_msg_id = str(_existing_run.get("user_message_id") or "")
                    _ex_final_msg_id = str(_existing_run.get("final_message_id") or "")
                    try:
                        await self._emit(
                            session_id,
                            _build_event(
                                session_id=session_id,
                                msg_type="ack",
                                event="received",
                                content="检测到重复请求，已返回既有运行结果",
                                role="system",
                                data={
                                    "message_id": _ex_user_msg_id,
                                    "run_id": _ex_run_id,
                                    "deduplicated": True,
                                },
                            ),
                            callback,
                        )
                        await self._emit(
                            session_id,
                            {
                                "type": "risk",
                                "event": "run.finished",
                                "event_id": f"rev_{uuid.uuid4().hex[:12]}",
                                "session_id": session_id,
                                "run_id": _ex_run_id,
                                "round_no": int(_existing_run.get("completed_rounds") or 0),
                                "data": {
                                    "state": str(_existing_run.get("state") or "completed"),
                                    "stop_reason": str(_existing_run.get("stop_reason") or ""),
                                    "completed_rounds": int(_existing_run.get("completed_rounds") or 0),
                                    "attempted_rounds": int(_existing_run.get("attempted_rounds") or 0),
                                    "final_message_id": _ex_final_msg_id,
                                    "usage": _existing_run.get("usage") or {},
                                    "deduplicated": True,
                                },
                            },
                            callback,
                        )
                        await self._emit(
                            session_id,
                            _build_event(
                                session_id=session_id,
                                msg_type="done",
                                event="done",
                                content="处理完成",
                                role="system",
                                data={"phase": "done", "deduplicated": True, "run_id": _ex_run_id},
                            ),
                            callback,
                        )
                    finally:
                        await self._cleanup_think_session(session_id)
                    return _final_text

        user_msg_id = await self._append_message(session_id, "user", user_input)

        try:
            from modules.memory.state_tool import ingest_user_turn
            await ingest_user_turn(self._get_session_repo(), session_id, user_msg_id, user_input, authored_text=authored_text)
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

            if prepare_search and user_input:
                from infra.user_state import restriction
                if not restriction("web_search", session_id):
                    await prepare_search(session_id, user_input)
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
                except (asyncio.QueueFull, asyncio.QueueEmpty, asyncio.InvalidStateError, RuntimeError) as e:
                    logger.warning(f"[调度回调] 阶段/安全事件投递失败，前端卡片可能丢失: {e}", exc_info=True)

            try:
                from modules.thinking.communication import get_message_bus
                get_message_bus().set_event_emitter(scheduler_event_callback, session_id=session_id)
            except Exception as e:
                logger.warning(f"[消息总线] 设置事件发射器失败 (非致命): {e}")

            try:
                from infra.security_gate import set_security_event_callback
                set_security_event_callback(scheduler_event_callback, session_id=session_id)
            except Exception as e:
                logger.warning(f"[安全门控] 设置事件回调失败 (非致命): {e}")

            async with self._lock:
                session_data = self.sessions.get(session_id, {})
                model_id = session_data.get("model_id", "large_primary")

            try:
                from modules.thinking.frontend_channel import confirm_frontend_delivery
                if not await confirm_frontend_delivery(session_id):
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

            last_ctx_tokens = 0
            last_ctx_window = _resolve_context_window("large")
            active_risk_spec = risk_spec
            risk_event_emitter = None
            if effective_mode == "risk":
                async def _emit_risk_event(ev: Dict[str, Any]) -> None:
                    nonlocal last_ctx_tokens, last_ctx_window
                    if isinstance(ev, dict) and ev.get("event") == "budget.updated":
                        try:
                            bdata = ev.get("data") or {}
                            rtok = int(bdata.get("used_tokens") or bdata.get("settled_tokens") or bdata.get("total_tokens") or 0)
                            if rtok > 0:
                                last_ctx_tokens = max(last_ctx_tokens, rtok)
                                win = last_ctx_window or _resolve_context_window("large")
                                ratio = round(min(max(rtok / win, 0.0), 1.0), 4) if win > 0 else 0.0
                                from modules.thinking import projections as _proj
                                _proj.emit_projection(session_id, "contextPressure", {
                                    "tokens": last_ctx_tokens,
                                    "window": win,
                                    "ratio": ratio,
                                })
                        except Exception as _cp_err:
                            logger.debug(f"[contextPressure] Risk 实时更新跳过: {_cp_err}")
                    await self._emit(session_id, ev, callback)

                risk_event_emitter = _emit_risk_event
                if active_risk_spec is None:
                    try:
                        from modules.thinking.risk.model_caller import build_risk_run_spec
                        async with self._lock:
                            sess = self.sessions.get(session_id) or {}
                            gen = int(sess.get("_risk_generation", 0) or 0) + 1
                            sess["_risk_generation"] = gen
                        active_risk_spec = build_risk_run_spec(
                            session_id=session_id,
                            user_message_id=user_msg_id,
                            client_request_id=client_request_id,
                            generation=gen,
                        )
                    except Exception as _spec_err:
                        err_text = f"无法启动 Risk 模式：{type(_spec_err).__name__}: {_spec_err}"
                        logger.error(f"[think] {err_text}")
                        await self._emit(
                            session_id,
                            _build_event(
                                session_id=session_id,
                                msg_type="error",
                                event="risk_start_failed",
                                content=err_text,
                                role="system",
                            ),
                            callback,
                        )
                        return ""

            orch_kwargs: Dict[str, Any] = {"model_id": model_id}
            if active_risk_spec is not None:
                orch_kwargs["risk_spec"] = active_risk_spec
                orch_kwargs["risk_caller"] = risk_caller
                orch_kwargs["risk_event_emitter"] = risk_event_emitter
                orch_kwargs["risk_repo"] = risk_repo
                orch_kwargs["risk_recaller"] = risk_recaller
                orch_kwargs["risk_private_repo"] = risk_private_repo
                orch_kwargs["risk_decision_fn"] = risk_decision_fn
                orch_kwargs["risk_autonomous_runner_fn"] = risk_autonomous_runner_fn

            scheduler_task = asyncio.create_task(
                self._orchestrator.process(
                    user_input,
                    scheduler_context,
                    short_term_memory,
                    scheduler_event_callback,
                    session_id,
                    **orch_kwargs,
                )
            )
            self.sessions[session_id]["scheduler_task"] = scheduler_task

            last_progress_emit = 0.0
            _last_bc_identity = None
            while True:
                if scheduler_task.done() and stage_queue.empty():
                    break
                now = time.time()
                if now - last_progress_emit >= 1.0:
                    last_progress_emit = now
                    current_phase = "scheduler_running" if not scheduler_task.done() else "finalizing"
                    (
                        active_experts,
                        active_supervisors,
                        large_model_info,
                        context_tokens,
                        context_window_size,
                        last_ctx_tokens,
                        last_ctx_window,
                    ) = self._collect_runner_progress(session_id, last_ctx_tokens, last_ctx_window)
                    elapsed_s = int(now - self.sessions.get(session_id, {}).get("started_at", now))
                    await self._emit(
                        session_id,
                        _build_event(
                            session_id=session_id,
                            msg_type="status",
                            event="thinking_progress",
                            content=f"思考中 {elapsed_s}s",
                            role="system",
                            data={
                                "phase": current_phase,
                                "badge": {"scheduler_running": "调度中", "finalizing": "收尾中"}.get(current_phase, "思考中"),
                                "elapsed_s": elapsed_s,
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
                    emitted, _last_bc_identity = await self._process_stage_event(
                        session_id, stage_event, _last_bc_identity, callback
                    )
                    if emitted:
                        streamed_stage_count += 1
                except asyncio.TimeoutError:
                    continue

            try:
                result = await scheduler_task
            except asyncio.CancelledError:
                return await self._handle_cancelled_think(session_id, callback)

            module_results = result.get("module_results", [])
            emitted_thinking = streamed_stage_count > 0
            if not emitted_thinking:
                emitted_thinking = await self._emit_fallback_module_results(
                    session_id, module_results, callback
                )

            for signal in result.get("decisions", {}).get("probe_signals", []):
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

            if result.get("risk_conflict"):
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="ack",
                        event="busy",
                        content="当前会话已有进行中的 Risk 任务，请等待或停止后再试",
                        role="system",
                        data={"conflict": True},
                    ),
                    callback,
                )
                return ""

            large_identity = _resolve_active_identity_name()
            risk_pending = result.get("risk_pending_finalization")
            if isinstance(risk_pending, dict):
                from modules.database.risk_repo import get_risk_repo
                from modules.thinking.risk.rounds import get_active_risk_run_registry
                rrepo = risk_repo or get_risk_repo()
                reg = get_active_risk_run_registry()
                run_id = str(risk_pending.get("run_id") or "")
                assistant_msg_id = await self._append_message(
                    session_id, "assistant", final_response,
                    identity_name=large_identity,
                )
                committed = False
                try:
                    committed = bool(rrepo.finalize_run_once(
                        run_id,
                        terminal_state=str(risk_pending.get("terminal_state") or "completed"),
                        stop_reason=str(risk_pending.get("stop_reason") or "fixed_completed"),
                        final_response=final_response,
                        final_message_id=assistant_msg_id,
                        completed_rounds=int(risk_pending.get("completed_rounds") or 0),
                        attempted_rounds=int(risk_pending.get("attempted_rounds") or 0),
                        usage=risk_pending.get("usage") or {},
                        expected_generation=int(risk_pending.get("generation") or 1),
                    ))
                finally:
                    if run_id:
                        reg.unregister(session_id, run_id)
                if not committed:
                    logger.warning(f"[think] Risk run_id={run_id} 终态已被其他路径提交，跳过重复完成事件")
                    return final_response
                _r_usage = risk_pending.get("usage") or {}
                risk_usage_tokens = int(_r_usage.get("used_tokens") or _r_usage.get("settled_tokens") or _r_usage.get("total_tokens") or 0)
                if risk_usage_tokens > 0:
                    last_ctx_tokens = max(last_ctx_tokens, risk_usage_tokens)
                await self._emit(
                    session_id,
                    {
                        "type": "risk",
                        "event": "run.finished",
                        "event_id": f"rev_{uuid.uuid4().hex[:12]}",
                        "session_id": session_id,
                        "run_id": run_id,
                        "round_no": int(risk_pending.get("completed_rounds") or 0),
                        "data": {
                            "state": str(risk_pending.get("terminal_state") or "completed"),
                            "stop_reason": str(risk_pending.get("stop_reason") or "fixed_completed"),
                            "completed_rounds": int(risk_pending.get("completed_rounds") or 0),
                            "attempted_rounds": int(risk_pending.get("attempted_rounds") or 0),
                            "final_message_id": assistant_msg_id,
                            "usage": risk_pending.get("usage") or {},
                        },
                    },
                    callback,
                )
            else:
                await self._append_message(
                    session_id, "assistant", final_response,
                    identity_name=large_identity,
                )
                assistant_msg_id = ""
                async with self._lock:
                    msgs = self.sessions.get(session_id, {}).get("messages", [])
                    if msgs and msgs[-1].get("id"):
                        assistant_msg_id = msgs[-1]["id"]

            if output_mode == "output":
                meta = self._build_response_meta(session_id, model_id)
                await self._emit(
                    session_id,
                    _build_event(
                        session_id=session_id,
                        msg_type="message",
                        event="assistant_message",
                        content=final_response,
                        role="main",
                        data={
                            "trace_id": result.get("trace_id", ""),
                            "output_mode": output_mode,
                            "message_id": assistant_msg_id,
                            "meta": meta,
                            "identity_name": large_identity,
                        },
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

            sub_sessions = []
            for mr in module_results:
                output = mr.get("output", {})
                if isinstance(output, dict) and "sub_sessions" in output:
                    sub_sessions = output["sub_sessions"]
                    break

            try:
                proc_flow = "\n".join(
                    self.sessions.get(session_id, {}).get("_process_flow", []) or []
                )
                proc_snapshot = self._collect_process_snapshot(session_id)
                if proc_flow or proc_snapshot:
                    await self._persist_process(session_id, proc_flow, proc_snapshot)
                self.sessions.setdefault(session_id, {})["_process_flow"] = []
            except (SQLAlchemyError, OSError) as e:
                logger.debug(f"[Process] 持久化过程流失败: {e}")

            try:
                from modules.thinking import projections
                projections.emit_runner_state(
                    session_id,
                    fallback_tokens=last_ctx_tokens,
                    fallback_window=last_ctx_window,
                )
            except Exception as e:
                logger.debug(f"[Projection] 发射模型状态失败 (非致命): {e}")

            # 统一在回合彻底结束（全部子模型停止、总指挥给出最终可见答复）后异步抽取本轮记忆（agent + risk 共用）
            _risk_term = str(risk_pending.get("terminal_state") or "") if isinstance(risk_pending, dict) else ""
            if (
                output_mode == "output"
                and _risk_term not in ("cancelled", "failed")
                and final_response
                and str(final_response).strip()
            ):
                try:
                    from modules.memory.threshold_extract import schedule_turn_end_extraction
                    schedule_turn_end_extraction(
                        session_id,
                        large_identity or model_id or "large::large_primary",
                        user_text=user_input,
                        assistant_text=final_response,
                        user_msg_id=user_msg_id,
                        assistant_msg_id=assistant_msg_id,
                    )
                except Exception as _ext_err:
                    logger.debug(f"[事件记忆] 回合结束调度失败 (非致命): {_ext_err}")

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
            await self._cleanup_think_session(session_id)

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
