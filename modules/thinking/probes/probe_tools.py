"""
探针管理工具 — 模型通过工具调用来控制探针

保留工具:
- deep_recall: 深度因果回忆（因果图+树下钻+事件召回）
- request_intermediate_response: 请求中途回复（大模型在专家工作时先回复用户）

已移除的遗留工具（功能已被控制工具替代）:
  probe_start, probe_stop, probe_list, persona_inject,
  recall_guidance, tool_download, probe_create, view_sub_session
"""
import asyncio
import threading
from typing import Dict, Any

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("probe_tools")

# 模块级存储：编排器注入的当前会话引导文本
# 按 (model_id, session_id) 双键存储，支持多 Large 模型共存。
# 多会话/多 runner 并发读写，必须加锁；会话结束时按 session_id 清理，避免跨会话串台与泄漏。
_session_guidance: Dict[tuple, Dict[str, str]] = {}
_guidance_lock = threading.RLock()
# 容量上限：会话异常结束（未走 close_session）时也不会无限增长；超限时淘汰最早写入的条目。
MAX_GUIDANCE_ENTRIES = 128


# @link:block FnModulesThinkingProbesProbeToolsSetSessionGuidance_0e231a = Structure
def set_session_guidance(session_id: str, guidance: Dict[str, str], model_id: str = "large_primary") -> None:
    """编排器调用，写入当前会话的引导文本（存副本，避免外部后续修改污染）"""
    with _guidance_lock:
        key = (model_id, session_id)
        _session_guidance.pop(key, None)  # 重写时刷新插入顺序（FIFO 淘汰最旧的“最后写入”）
        _session_guidance[key] = dict(guidance)
        while len(_session_guidance) > MAX_GUIDANCE_ENTRIES:
            _session_guidance.pop(next(iter(_session_guidance)))


def get_session_guidance(model_id: str, session_id: str) -> Dict[str, str]:
    """读取会话引导文本（返回副本，调用方改不动共享状态）"""
    with _guidance_lock:
        return dict(_session_guidance.get((model_id, session_id), {}))


def clear_session_guidance(session_id: str = "", model_id: str = "") -> None:
    """清理引导文本：不传参清全部；只传 session_id 清该会话所有模型；两者都传清单条。"""
    with _guidance_lock:
        if not session_id and not model_id:
            _session_guidance.clear()
            return
        for key in [
            k for k in _session_guidance
            if (not session_id or k[1] == session_id) and (not model_id or k[0] == model_id)
        ]:
            _session_guidance.pop(key, None)


# ============================================================================
# deep_recall — 深度因果回忆
# ============================================================================

# @link:block FnModulesThinkingProbesProbeToolsDeepRecall_2e2ac4 = Structure
@ToolRegistry.register(
    "deep_recall",
    description="深度因果回忆 — 当需要分析原因、预测后果、归纳规律时使用。比普通记忆检索更深，能给出因果链路和规律结论（默认仅限当前调用者自身记忆）。",
    params={
        "query": "查询内容（如\"项目延期的原因\"）",
        "depth_level": "1=标准（默认），2=深度（2跳邻域+全树遍历）",
        "max_events": "最多返回佐证事件数，默认5",
        "owner_id": "可选，留空默认仅限自身；总指挥显式传 '*' 可全局检索或传指定目标；主管可传名下创建的下级实例",
    },
    risk_level="LOW",
    category="query",
    tags=["memory", "causal"],
    core=True,
)
def deep_recall(
    query: str, depth_level: int = 1, max_events: int = 5, owner_id: str = "", **kwargs
) -> Dict[str, Any]:
    """执行深度因果回忆（服务端强制权限隔离）"""
    import asyncio
    from infra.memory_scope import get_memory_access_context, resolve_memory_access
    from modules.memory.depth_recall import DepthRecallScheduler
    from modules.memory.result_fusion import format_deep_recall_result

    decision = resolve_memory_access("read", requested_owner_id=str(owner_id or ""))
    if not decision.allowed:
        logger.warning(f"[deep_recall] 权限拒绝: requested_owner={owner_id!r}, reason={decision.reason}")
        return {
            "success": False,
            "error": f"记忆访问被拒绝: {decision.reason}",
            "denied": True,
        }
    if decision.scope == "pet":
        return {
            "success": False,
            "error": "桌宠作用域不支持全局因果深度回忆，请改用 event_query",
            "denied": True,
        }

    tmp_loop = None
    try:
        scheduler = DepthRecallScheduler()
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            # 本线程没有当前事件循环：asyncio.run() 收尾时会把当前循环置空，
            # 工作线程本来就一个都没有。同步工具的入口不能因此报
            # "There is no current event loop"——临时建一个，用完关掉。
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            tmp_loop = loop
        ctx = get_memory_access_context()
        coro = scheduler.deep_recall(
            query,
            max_results=max_events,
            depth_level=depth_level,
            owner_ids=None if decision.allow_global else decision.allowed_owner_ids,
            allow_global=decision.allow_global,
            session_id=ctx.session_id if ctx else "", task_id=ctx.task_id if ctx else "",
        )
        if loop.is_running():
            result = asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=30)
        else:
            result = loop.run_until_complete(coro)

        if result.success and not result.fallback:
            formatted = format_deep_recall_result(result, max_events=max_events)
            return {
                "success": True,
                "result": formatted,
                "causal_chains": len(result.causal_chains),
                "supporting_events": len(result.supporting_events),
            }
        return {
            "success": False,
            "error": f"深度回忆未找到因果关联 ({result.error})",
            "hint": "请尝试使用普通记忆检索(event_query)",
        }
    except Exception as e:
        logger.error(f"[deep_recall] 失败: {e}")
        return {"success": False, "error": str(e)}
    finally:
        if tmp_loop is not None:
            tmp_loop.close()
            asyncio.set_event_loop(None)


# ============================================================================
# request_intermediate_response — 中途回复
# ============================================================================

# @link:block FnModulesThinkingProbesProbeToolsRequestIntermediateResponse_a7170c = Structure
@ToolRegistry.register(
    "request_intermediate_response",
    description=(
        "请求从当前已完成的思考中提取中间回复，发送给用户。"
        "用于大模型在主管/专家仍在工作时，先给用户一个初步答案。"
        "中间回复会以 [preliminary] 前缀显示给用户，最终回复不受影响。"
    ),
    params={
        "max_length": "可选，中间回复最大长度（字符），默认 500",
    },
    risk_level="LOW",
    category="mutation",
)
def request_intermediate_response(
    max_length: int = 500,
    **kwargs,
) -> Dict[str, Any]:
    """请求中途回复 — 大模型可以在专家工作时先回复用户"""
    try:
        caller_role = kwargs.get("_caller_role", "large")
        intermediate_text = ""

        # 尝试从 CognitiveBlackboard 获取最近的思考内容
        try:
            from modules.thinking.multi_model_orchestrator import get_active_sessions
            for s in get_active_sessions():
                bb = s.get("blackboard")
                if bb:
                    entries = bb.read_dialog(limit=10)
                    thoughts = [e for e in entries if e.get("type") == "thought"]
                    if thoughts:
                        latest = thoughts[-1]
                        content = latest.get("content", "")
                        import re
                        cleaned = re.sub(r'【[^】]+】', '', content)
                        cleaned = re.sub(r'<tool_use>.*?</tool_use>', '', cleaned, flags=re.DOTALL)
                        paragraphs = [p.strip() for p in cleaned.split('\n\n') if len(p.strip()) > 20]
                        if paragraphs:
                            # 预览长度上限：按保守中文比例换算为字符数
                            max_chars = max(max_length // 4, 50) * 2
                            intermediate_text = paragraphs[-1][:max_chars]
                            break
        except Exception as _swallowed_err:
            logger.debug(f"[request_intermediate_response] ignored Exception: {_swallowed_err}")

        if not intermediate_text:
            return {
                "success": False,
                "error": "暂无足够的思考内容可用于中间回复",
            }

        # 通过 MessageBus 发送 preliminary_response 事件
        try:
            from modules.thinking.communication.message_bus import (
                Message, MessageType, get_message_bus,
            )
            bus = get_message_bus()
            msg = Message(
                msg_type=MessageType.BROADCAST,
                sender="probe_tools",
                recipient="broadcast",
                content={
                    "action": "preliminary_response",
                    "content": intermediate_text,
                    "caller_tier": caller_role,
                },
                metadata={"event": "preliminary_response"},
            )
            try:
                asyncio.get_running_loop().create_task(bus.send(msg))
            except RuntimeError as _swallowed_err:
                logger.debug(f"[request_intermediate_response] ignored RuntimeError: {_swallowed_err}")
        except Exception as e:
            logger.warning(f"[intermediate_response] MessageBus 发送失败: {e}")

        logger.info(
            f"[intermediate_response] {caller_role} 发送中途回复 "
            f"({len(intermediate_text)} 字符)"
        )
        return {
            "success": True,
            "content": intermediate_text,
            "message": f"中途回复已发送 ({len(intermediate_text)} 字符)\n{intermediate_text[:200]}",
        }

    except Exception as e:
        logger.error(f"[intermediate_response] 失败: {e}")
        return {"success": False, "error": str(e)}
