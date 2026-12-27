"""桌宠独立 ReAct 循环骨架 — 循环本体由用户亲自设计

桌宠页面的对话不再走「会话 + 全局模型」的旧链路，而是运行一个独立的
ReAct 循环。本文件定义接口、默认直答实现（direct）与注册表：

- PetReactLoop  抽象基类：所有循环实现的统一契约
- DirectLoop    默认实现：上下文 + 历史 + 人设 → LLM 直答（保持原行为）
- CustomLoop    桌宠专属循环（用户设计）：8k 本地模型 / 512 输出 / 思考间隔
                / 独立工具管控，见类 docstring
- build_react_loop()  按 PetConfig.loop_type 实例化循环
"""
import asyncio
import sqlite3
import json
import math
import re
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Type

from utils.logger import setup_logger
from modules.desktop_pet.react_loop_tools import CustomLoopToolsMixin

# on_message 有两种调用约定：普通一轮回复 on_message(text)，工具观察
# on_message(obs, is_tool=True)（见 pet_engine.stream_chat 的同名回调）
OnMessage = Callable[..., None]

if TYPE_CHECKING:
    from modules.desktop_pet.pet_engine import PetEngine

logger = setup_logger("pet_react_loop")


class PetReactLoop(ABC):
    """桌宠 ReAct 循环契约"""

    name: str = "base"

# @link:block FnModulesDesktopPetReactLoopRun_513825 = Structure
    @abstractmethod
    async def run(
        self,
        engine: "PetEngine",
        text: str,
        on_token: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_message: Optional[OnMessage] = None,
        extra_system: str = "",
    ) -> str:
        """执行一次完整循环，返回桌宠回复文本（空串表示放弃回复）。

        on_token 非 None 时表示需要流式产出：循环应把产出逐 token 回调给
        on_token（同步回调），并在结束时返回完整文本。
        on_reasoning 接收模型思考过程，on_message 接收一轮完整回复。
        extra_system 为外部注入的系统提示（如互动动作 prompt、状态描述）。
        """


class DirectLoop(PetReactLoop):
    """默认直答循环：上下文 + 历史 + 人设 → LLM → 返回回复

    - 非流式：等价于旧 pet_engine.chat 的行为（持久化由 engine.chat() 的 save_pair 负责）
    - 流式：逐 token 回调 on_token、思考过程回调 on_reasoning、
      完整回复经 on_message 上报（由 engine 层持久化 + 注入轮次完成标记）
    存储与配置来源均为桌宠独立设施（pet.db / PetConfig）。
    """

    name = "direct"

# @link:block FnModulesDesktopPetReactLoopRun_155ac9 = Structure
    async def run(
        self,
        engine: "PetEngine",
        text: str,
        on_token: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_message: Optional[OnMessage] = None,
        extra_system: str = "",
        on_tool: Optional[Callable[[str, dict], None]] = None,
    ) -> str:
        """单轮 ReAct：一次完整 think→tool→observe→answer，不计时不循环"""
        cfg = engine.config
        raw_mt = cfg.get("max_output_tokens")
        try:
            max_tokens = int(512 if (raw_mt is None or isinstance(raw_mt, bool)) else raw_mt)
        except (TypeError, ValueError):
            max_tokens = 512
        max_tokens = max(1, min(32768, max_tokens))
        tools_enabled = bool(cfg.get("tools_enabled", True))

        context = await engine.build_context(text)
        combined = "\n\n".join(x for x in [context, extra_system] if x)
        messages = engine.build_messages(text, extra_system=combined)
        allowed = CustomLoop._allowed_tools(cfg)
        CustomLoop._run_allowed_tools = allowed
        native_tools = CustomLoop._native_tools() if tools_enabled else []
        if tools_enabled:
            listing = CustomLoop._tool_listing()
            if listing:
                messages.append(_tool_message(listing))

        loop = CustomLoop()
        reply = await loop._react_cycle(
            engine, messages, max_tokens, native_tools, tools_enabled,
            on_token, on_reasoning, None, allowed_tools=allowed, on_tool=on_tool,
        )
        if reply:
            if on_message is not None:
                on_message(reply)
            logger.info(f"[Pet] 对话 (input_len={len(text)}, reply_len={len(reply)})")
        return reply


class CustomLoop(CustomLoopToolsMixin, PetReactLoop):
    """桌宠专属 ReAct 循环（用户设计的规格落地）

    设计规格（8k 本地模型约束下）：
    - 模型：本地 8k 上下文，单次思考最大输出 512 token（max_output_tokens）。
    - 思考间隔（min_think_interval）：每轮思考结束后的静默时间，
      从「前一次思考结束」时刻起算（now - last_think_end >= 间隔）。
    - 思考循环：思考 → 输出工具名则执行工具 → 观察结果 → 再次思考，
      最多 max_loop_rounds 轮；思考输出为纯文本时结束循环。
    - 工具系统独立管控：桌宠白名单（PET_TOOL_WHITELIST）+ tools_enabled 开关；
      优先用完整 OpenAI tools 数组（含 JSON Schema 参数描述）走原生 tool_calls
      协议（role=tool 观察回填）；provider 不支持时降级为「模型只输出工具名」
      的文本协议（文本清单 + JSON/括号解析）。基础工具复用项目 ToolManager。
    - 上下文管理独立：最近 max_history 条对话（默认 8，≤4096 token，用户/AI
      各算）；记忆复用 PetMemory 只取 top2；感知复用感知系统（仅自主探索开启时）。

    挂载：注册为 "custom"，PetConfig.loop_type 设为 "custom" 即启用。
    """

    name = "custom"
    _run_allowed_tools: Optional[set] = None

    # 空拍退避默认倍率上限（参考 Cortico Heartbeat）：连续空拍间隔按 2^n 增长，到上限封顶。
    # 可通过配置 idle_backoff_max 覆盖（≥1，设 1 = 关闭退避）；循环永不因空拍终止。
    IDLE_BACKOFF_MAX_DEFAULT = 8

# @link:block FnModulesDesktopPetReactLoopIdleBackoffMult_8b79d9 = Structure
    @staticmethod
    def _idle_backoff_mult(empty_streak: int, cap: float = IDLE_BACKOFF_MAX_DEFAULT) -> float:
        """空拍退避倍率：连续空输出 n 次 → 2^n（封顶 cap）。

        任意真实产出（正文/工具调用）复位为 1；用户发消息会开新循环，同样复位。
        cap <= 1 时恒为 1（退避关闭）。
        """
        try:
            raw_cap = float(CustomLoop.IDLE_BACKOFF_MAX_DEFAULT if isinstance(cap, bool) else cap)
            cap = max(1.0, min(64.0, raw_cap)) if math.isfinite(raw_cap) else float(CustomLoop.IDLE_BACKOFF_MAX_DEFAULT)
        except (TypeError, ValueError):
            cap = float(CustomLoop.IDLE_BACKOFF_MAX_DEFAULT)
        # 指数先钉顶再取幂：2.0**1024 会 OverflowError（先乘后 min 挡不住），
        # 永不终止循环下空拍计数无上界，必须防溢出。2^60 已远超任何倍率上限。
        try:
            streak_int = 0 if isinstance(empty_streak, bool) else int(empty_streak)
        except (TypeError, ValueError):
            streak_int = 0
        exp = min(max(0, streak_int), 60)
        return min(2.0 ** exp, cap)
    # 桌宠工具白名单（基础工具复用项目 ToolManager，只开放轻量查询/操作）
    PET_TOOL_WHITELIST = {
        "web_search", "web_fetch",
        "calc", "calc_advanced", "calc_sum", "calc_avg",
        "todo", "open_app", "list_directory",
        # 感知工具（已注册在 infra/tool_manager/tools/perception_tools.py）
        "understand_screen", "detect_ui_elements", "transcribe_audio",
        # 环境查询
        "list_windows", "get_mouse_position",
        # 记忆回忆 / 自主记忆与因果图管理（scope 由 _run_tool 自动注入 pet）
        "event_query", "memory_manage",
        # 只读查询工具（LOW risk / query 类，pet 角色的权限正好允许 query）：
        # 本地文件与目录、git 只读、知识库检索、代码定位、MCP 状态、历史与记忆检索。
        "read", "directory_tree", "git_status", "git_diff",
        "knowledge_list", "knowledge_search",
        "find_definition", "find_references", "get_function_signature",
        "list_dependencies", "mcp_discover", "mcp_server_status",
        "blackboard_history", "memory_match", "memory_score", "tools_search",
        # 桌宠自主节奏控制、自我演化、给主人发邮件与主动弹出/收起顶层毛玻璃对话框、动作/表情包/弹窗/语音
        "sleep", "evolve_self", "send_owner_email", "show_dialog",
        "pet_control_action", "send_sticker", "pet_send_popup", "pet_send_voice",
    }

    # 自主探索类工具：屏幕/窗口/剪贴板、本地文件、代码检索、知识库、网络搜索。
    # self_exploration_enabled=False 时从运行期白名单剔除，避免用户不希望 AI 乱翻隐私。
    EXPLORATION_TOOLS = {
        "web_search", "web_fetch",
        "list_directory", "read", "directory_tree",
        "git_status", "git_diff", "list_dependencies",
        "knowledge_list", "knowledge_search",
        "find_definition", "find_references", "get_function_signature",
        "mcp_discover", "mcp_server_status", "tools_search",
        "understand_screen", "detect_ui_elements", "transcribe_audio",
        "list_windows", "get_mouse_position",
        # 全局事件/黑板历史可跨会话检索隐私内容；桌宠自身记忆仍由 PetMemory 注入
        "event_query", "blackboard_history",
    }

# @link:block FnModulesDesktopPetReactLoopAllowedTools_fa219d = Structure
    @staticmethod
    def _exploration_enabled(config: Optional[Dict]) -> bool:
        """自主探索开关；缺省关闭（隐私优先）。"""
        return bool((config or {}).get("self_exploration_enabled", False))

    @staticmethod
    def _allowed_tools(config: Optional[Dict]) -> set:
        """从配置读取允许的工具集；空/未配置时回退到类默认白名单。

        安全边界：配置项 tools_whitelist 必须与 PET_TOOL_WHITELIST 取交集，
        禁止通过配置越权暴露白名单之外的高危内置工具；sleep 始终允许用于节律休眠。
        自主探索关闭时，EXPLORATION_TOOLS 即使被勾选也不会进入运行期白名单。
        """
        names = None
        if isinstance(config, dict):
            wl = config.get("tools_whitelist")
            if isinstance(wl, list) and wl:
                names = [str(x) for x in wl if str(x).strip()]
        if not names:
            allowed = set(CustomLoop.PET_TOOL_WHITELIST)
        else:
            allowed = (set(names) & set(CustomLoop.PET_TOOL_WHITELIST)) | {"sleep"}
        if not CustomLoop._exploration_enabled(config):
            allowed = (allowed - CustomLoop.EXPLORATION_TOOLS) | {"sleep"}
        return allowed

    # 桌宠循环内置工具（由 CustomLoop 直接处理，不经 ToolManager）
    PET_BUILTIN_TOOLS: Dict[str, Dict[str, Any]] = {
        "sleep": {
            "description": (
                "在用户设定的基础思考间隔之上，额外增加本次休眠秒数（0~3600 秒）。"
                "当用户正在专注工作、暂无事可做或想安静待一会儿时调用，减少打扰与 API 调用频率。"
            ),
            "params": {
                "seconds": {
                    "type": "number",
                    "description": "额外增加的休眠秒数（0~3600），将叠加在基础思考间隔之上。",
                },
                "reason": {
                    "type": "string",
                    "description": "可选，说明额外休眠的原因。",
                },
            },
        },
        "evolve_self": {
            "description": (
                "桌宠自主成长工具：把新发现的事实、养成的习惯、偏好写进桌宠独立记忆本（前端记忆页立即可见），"
                "或安全追加自己的性格特点/口癖/观察习惯到当前人设的【自主成长与习惯】段（只追加，绝不覆盖主人原人设）。"
            ),
            "params": {
                "action": {
                    "type": "string",
                    "enum": ["add_habit", "add_preference", "add_fact", "add_event", "append_persona"],
                    "description": (
                        "必填：add_habit（记习惯）/ add_preference（记偏好）/ add_fact（记事实）"
                        "/ add_event（记经历）/ append_persona（向当前人设追加一条自身性格或习惯）"
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "必填：具体内容（简明自然，≤120 字）",
                },
            },
        },
        "show_dialog": {
            "description": (
                "弹出桌面毛玻璃对话框到所有窗口最上层让用户看见（不会抢占用户输入焦点）。"
                "仅在确有重要提醒、想主动让用户看到一句话或需要收起对话框时调用；"
                "支持 mode='show'（弹出并显示 text，可设 ttl_ms 自动消失或 0 常驻）与 mode='hide'（收起）。"
            ),
            "params": {
                "text": {
                    "type": "string",
                    "description": "要展示在毛玻璃对话框中的简短文字（mode='show' 时建议填写，≤80 字最佳）。",
                },
                "mode": {
                    "type": "string",
                    "enum": ["show", "hide"],
                    "description": "可选，默认 show（弹出到最上层让用户看见）；传 hide 收起毛玻璃对话框。",
                },
                "ttl_ms": {
                    "type": "number",
                    "description": "可选，消息自动消失毫秒数（默认 8000，设 0 表示常驻不自动消失）。",
                },
            },
        },
    }

    # 单次额外休眠上限（秒），避免模型输出异常大值导致桌宠长期无响应
    MAX_EXTRA_SLEEP_SECONDS = 3600.0

    _TOOL_JSON_RE = re.compile(r"\{\s*\"tool\"\s*:\s*\"([^\"}]+)\"", re.S)
    _TOOL_BRACKET_RE = re.compile(r"\[tool\s*:\s*([A-Za-z0-9_\-]+)\s*\]", re.I)

# @link:block FnModulesDesktopPetReactLoopInit_d77142 = Structure
    def __init__(self):
        self._last_think_end = 0.0  # 上次思考结束时刻（跨 chat 生效）
        # 用户连续无回复计数：用户说了话、本轮却没产出任何回复 → +1；
        # 一旦回复用户 → 复位 0。退避倍率按这个计数增长。
        self._no_reply_streak = 0
        # 连续空拍计数（跨单次定时循环保持退避节律；任意产出后清零）
        self._empty_cycle_streak = 0
        # 桌宠自主决定的额外休眠秒数（叠加在用户设置的 min_think_interval 之上，每轮消费一次）
        self._extra_sleep = 0.0
        # 最近一次单轮结束后计算出的下一次定时启动延迟（秒）
        self._last_next_delay = 0.0

    def compute_next_delay(
        self,
        cfg: Optional[Dict] = None,
        *,
        consume_extra_sleep: bool = True,
    ) -> float:
        """计算下一次定时启动前需要等待的秒数（基础间隔 × 退避倍率 + 桌宠自主额外休眠）。"""
        c = cfg or {}
        try:
            raw_iv = c.get("min_think_interval")
            iv = float(0.0 if (raw_iv is None or isinstance(raw_iv, bool)) else raw_iv)
            interval = max(0.0, min(3600.0, iv)) if math.isfinite(iv) else 5.0
        except (TypeError, ValueError):
            interval = 5.0
        try:
            raw_bc = c.get("idle_backoff_max")
            bc = float(1.0 if (raw_bc is None or isinstance(raw_bc, bool)) else raw_bc)
            backoff_cap = max(1.0, min(64.0, bc)) if math.isfinite(bc) else float(self.IDLE_BACKOFF_MAX_DEFAULT)
        except (TypeError, ValueError):
            backoff_cap = float(self.IDLE_BACKOFF_MAX_DEFAULT)
        try:
            raw_es = getattr(self, "_extra_sleep", 0.0)
            es = float(0.0 if (raw_es is None or isinstance(raw_es, bool)) else raw_es)
            extra_sleep = max(0.0, min(self.MAX_EXTRA_SLEEP_SECONDS, es)) if math.isfinite(es) else 0.0
        except (TypeError, ValueError):
            extra_sleep = 0.0
        if consume_extra_sleep:
            self._extra_sleep = 0.0
        eff_streak = max(
            int(getattr(self, "_no_reply_streak", 0) or 0),
            int(getattr(self, "_empty_cycle_streak", 0) or 0),
        )
        backoff = self._idle_backoff_mult(eff_streak, backoff_cap)
        base = interval if interval > 0 else (1.0 if (backoff > 1 or eff_streak > 0) else 0.0)
        delay = max(0.0, base * backoff + extra_sleep)
        if not math.isfinite(delay):
            delay = 5.0
        self._last_next_delay = delay
        return delay

    # ── 主入口 ──

    # @link:block PetReactCycle = Loop(Think · (Tool · Observe | Emit))
    async def _react_cycle(
        self,
        engine: "PetEngine",
        messages: list,
        max_tokens: int,
        native_tools: list,
        tools_enabled: bool,
        on_token: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_message: Optional[OnMessage] = None,
        max_steps: int = 10,
        allowed_tools: Optional[set] = None,
        on_tool: Optional[Callable[[str, dict], None]] = None,
        budget_chars: int = 20000,
    ) -> str:
        """标准 ReAct 单轮：think → tool → observe → think → … → 纯文本答案返回。

        工具轮之间不等待，快速连续；拿到纯文本（非工具调用）即返回本轮答案。
        空输出直接继续（cycle 内不等，由外层轮间计时控制）。
        返回本轮文本答案（空串表示本轮无产出）。
        """
        from infra.model.base_model import ChatMessage

        allowed = allowed_tools if allowed_tools is not None else set(self.PET_TOOL_WHITELIST)
        obs = ""
        used_tool = False
        obs_limit = 2400 if budget_chars >= 40000 else 800
        tools_chars = len(json.dumps(native_tools, ensure_ascii=False)) if native_tools else 0
        for step in range(1, max_steps + 1):
            # 上下文预算保护（首步必试，避免 mock/短上下文误杀）
            if step > 1 and self._context_overflow(
                messages,
                budget_chars=budget_chars,
                extra_chars=tools_chars,
            ):
                logger.info(f"[Pet] ReAct 内上下文接近预算上限 ({budget_chars} chars)，结束本轮")
                return ""
            # @link:block PetThink = Think
            out = await self._think(
                engine, messages, max_tokens, step, obs,
                on_token, on_reasoning, tools=native_tools,
            )
            tool_calls = out.get("tools") or (
                [{
                    "tool": out["tool"],
                    "params": out.get("params") or {},
                    "tool_call_id": out.get("tool_call_id"),
                }]
                if out.get("tool") else []
            )
            if tool_calls:
                used_tool = True
                for tc_idx, tc_item in enumerate(tool_calls):
                    tool_name = tc_item["tool"]
                    tool_params = tc_item.get("params") or {}
                    raw_call_id = tc_item.get("tool_call_id")
                    tool_call_id = raw_call_id or f"pet_{step}_{tc_idx}_{tool_name}"
                    if on_tool:
                        try:
                            on_tool("tool_call", {
                                "call_id": tool_call_id, "name": tool_name,
                                "args": tool_params, "status": "running",
                            })
                        except Exception as e:
                            logger.warning(f"[Pet] on_tool(tool_call) 失败，工具卡片可能不显示: {e}")
                    tool_ok = True
                    if tools_enabled and tool_name in allowed:
                        # @link:block PetTool = Tool
                        obs = await self._run_tool(engine, tool_name, tool_params, max_chars=obs_limit)
                        if isinstance(obs, str) and (
                            obs.startswith(f"工具 {tool_name} 执行失败")
                            or obs.startswith(f"工具 {tool_name} 不存在")
                            or obs.startswith(f"[{tool_name} 结果] 失败")
                        ):
                            tool_ok = False
                    else:
                        obs = f"工具 {tool_name} 不可用（未启用或不在桌宠白名单）"
                        tool_ok = False
                    if on_tool:
                        try:
                            on_tool("tool_result", {
                                "call_id": tool_call_id, "name": tool_name,
                                "args": tool_params, "status": "ok" if tool_ok else "error",
                                "preview": str(obs)[:400],
                            })
                        except Exception as e:
                            logger.warning(f"[Pet] on_tool(tool_result) 失败，工具结果卡片可能不显示: {e}")
                    # @link:block PetObserve = Observe
                    obs = self._observe(obs, max_chars=obs_limit)
                    if raw_call_id:
                        messages.append(ChatMessage(role="tool", content=obs, tool_call_id=raw_call_id))
                    else:
                        messages.append(_tool_message(f"【工具观察】{obs}"))
                    # 工具轮的 on_message(obs) 是回调上报，调用名不在 Emit 原子证据表内；
                    # 该出口已由外层 PetReactCycle 的 (Tool · Observe | Emit) 声明覆盖，
                    # 这里不再单独起块名（同名块会触发 E005，且无证据触发 E002）。
                    if on_message:
                        on_message(obs, True)  # 工具观察：持久化但不触发记忆提炼
                continue  # 工具轮：不等待，立即下一 think
            text = (out.get("text") or "").strip()
            if text:
                messages.append(ChatMessage(role="assistant", content=text))
                # 不在这里 on_message：由外层 run() 做重复检查后再上报，避免复述也被持久化
                # @link:block PetReactEmit = Emit
                return text
            # 空输出（安静一会儿）：立即结束本拍交由外层按节律休眠，避免单拍内零休眠狂刷 max_steps 次 LLM
            return ""
        # 工具步数耗尽但已执行过工具：补一次无工具纯文本收尾，避免忙活多步却静默空回
        # @link:block PetReactWrapUp = Think · Emit
        if used_tool:
            logger.info(f"[Pet] 已达单轮工具上限 (max_steps={max_steps})，执行纯文本收尾总结")
            wrap_msgs = list(messages) + [ChatMessage(
                role="user",
                content="（本轮工具查看次数已到上限，请直接基于刚才看到的内容自然回复主人，不要再调用工具。）",
            )]
            try:
                final_out = await self._think(
                    engine, wrap_msgs, max_tokens, max_steps + 1, obs,
                    on_token, on_reasoning, tools=None,
                )
                final_text = (final_out.get("text") or "").strip()
                if final_text:
                    messages.append(ChatMessage(role="assistant", content=final_text))
                    return final_text
            except Exception as e:
                logger.warning(f"[Pet] 工具上限收尾总结失败: {e}")
        return ""

    # @link:block PetLoop
    async def run(
        self,
        engine: "PetEngine",
        text: str,
        on_token: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_message: Optional[OnMessage] = None,
        extra_system: str = "",
        on_tool: Optional[Callable[[str, dict], None]] = None,
        max_rounds: Optional[int] = None,
        skip_initial_wait: bool = False,
        on_cycle_done: Optional[Callable[[int, str], None]] = None,
    ) -> str:
        """执行单次 ReAct 循环并返回本轮产出（不再使用 while 无限循环）。

        每次调用均重新读取 engine.config、上下文与工具白名单，确保「自主探索」等配置开关
        即时生效；结束后通过 compute_next_delay() 计算下一次定时启动的延迟（含基础间隔、
        空拍/无回复退避与桌宠自主 sleep），由外层定时器（PetEngine / Pet.vue）按时再次触发。
        """
        cfg = engine.config

        # @link:block PetThrottle = Throttle
        try:
            raw_iv = cfg.get("min_think_interval")
            iv = float(0.0 if (raw_iv is None or isinstance(raw_iv, bool)) else raw_iv)
            interval = max(0.0, min(3600.0, iv)) if math.isfinite(iv) else 5.0
        except (TypeError, ValueError):
            interval = 5.0
        try:
            raw_bc = cfg.get("idle_backoff_max")
            bc = float(1.0 if (raw_bc is None or isinstance(raw_bc, bool)) else raw_bc)
            backoff_cap = max(1.0, min(64.0, bc)) if math.isfinite(bc) else float(self.IDLE_BACKOFF_MAX_DEFAULT)
        except (TypeError, ValueError):
            backoff_cap = float(self.IDLE_BACKOFF_MAX_DEFAULT)
        tools_enabled = bool(cfg.get("tools_enabled", True))
        raw_mt = cfg.get("max_output_tokens")
        try:
            max_tokens = int(512 if (raw_mt is None or isinstance(raw_mt, bool)) else raw_mt)
        except (TypeError, ValueError):
            max_tokens = 512
        max_tokens = max(1, min(32768, max_tokens))

        # 1. 上下文：人设 + 历史 + 独立记忆/感知 + 用户输入（每轮新鲜构建）
        context = await engine.build_context(text)
        combined = "\n\n".join(x for x in [context, extra_system] if x)
        messages = engine.build_messages(text, extra_system=combined)
        allowed = self._allowed_tools(cfg)
        self.__class__._run_allowed_tools = allowed
        native_tools = self._native_tools() if tools_enabled else []
        if tools_enabled:
            listing = self._tool_listing()
            if listing:
                messages.append(_tool_message(listing))

        is_user_turn = bool((text or "").strip())
        # 用户主动发消息时清除上轮残留的自主额外休眠与长定时延迟，保证可立即打断睡眠
        if is_user_turn:
            self._extra_sleep = 0.0
            self._last_next_delay = 0.0
        budget_chars = self._resolve_context_budget(cfg)
        tools_chars = len(json.dumps(native_tools, ensure_ascii=False)) if native_tools else 0

        if self._context_overflow(messages, budget_chars=budget_chars, extra_chars=tools_chars):
            self._trim_messages_to_budget(messages, budget_chars=budget_chars, extra_chars=tools_chars)
        if self._context_overflow(messages, budget_chars=budget_chars, extra_chars=tools_chars):
            total_chars = tools_chars + sum(len(getattr(m, "content", "") or "") for m in messages)
            logger.info(f"[Pet] 上下文超预算 ({total_chars} > {budget_chars} chars)，跳过本轮思考")
            self.compute_next_delay(cfg, consume_extra_sleep=False)
            if on_cycle_done:
                try:
                    on_cycle_done(1, "")
                except Exception as _exc:
                    logger.debug("[Pet] on_cycle_done 回调异常: %s", _exc)
            return ""

        # 2. 冷却保护：外层定时器已经等待过 next_delay 时 wait<=0 直接执行；
        # 若调用方未等冷却就连续直接调用 run()，仍按距上次思考结束的剩余时间静默等待。
        # 用户主动发新消息（skip_initial_wait=True 或 max_rounds is not None）直接响应不等待。
        if not skip_initial_wait and max_rounds is None and self._last_think_end > 0:
            eff_streak = max(
                int(getattr(self, "_no_reply_streak", 0) or 0),
                int(getattr(self, "_empty_cycle_streak", 0) or 0),
            )
            backoff = self._idle_backoff_mult(eff_streak, backoff_cap)
            base = interval if interval > 0 else (1.0 if (backoff > 1 or eff_streak > 0) else 0.0)
            extra_sleep = max(0.0, float(getattr(self, "_extra_sleep", 0.0) or 0.0))
            self._extra_sleep = 0.0
            required_gap = max(base * backoff + extra_sleep, float(getattr(self, "_last_next_delay", 0.0) or 0.0))
            wait = self._last_think_end + required_gap - time.time()
            if not math.isfinite(wait):
                wait = 0.0
            else:
                wait = min(wait, 86400.0)
            if wait > 0:
                label = f"退避×{backoff:g}" if backoff > 1 else "正常"
                if extra_sleep > 0:
                    label = f"{label} + 桌宠自主休眠 {extra_sleep:g}s"
                logger.info(f"[Pet] 轮前冷却等待（{label}），{wait:.1f}s 后开始本轮思考")
                if on_token:
                    on_token("\x00SLEEP\x00" + json.dumps(
                        {"sleeping": True, "seconds": round(wait, 1), "reason": label},
                        ensure_ascii=False,
                    ))
                try:
                    change_note = await self._wait_with_screen_watch(
                        wait,
                        cfg=cfg,
                        extra_sleep=extra_sleep,
                    )
                    if change_note:
                        from infra.model.base_model import ChatMessage
                        messages.append(ChatMessage(role="user", content=change_note))
                finally:
                    if on_token:
                        on_token("\x00SLEEP\x00" + json.dumps({"sleeping": False, "seconds": 0}, ensure_ascii=False))

        # 3. 执行单轮完整 ReAct（内含 think→tool→observe 微循环，无外层 while）
        answer = await self._react_cycle(
            engine, messages, max_tokens, native_tools, tools_enabled,
            on_token, on_reasoning, on_message, allowed_tools=allowed, on_tool=on_tool,
            budget_chars=budget_chars,
        )
        self._last_think_end = time.time()

        if not answer:
            self._empty_cycle_streak += 1
            if is_user_turn:
                self._no_reply_streak += 1
            next_delay = self.compute_next_delay(cfg, consume_extra_sleep=True)
            logger.info(
                f"[Pet] 本轮无产出（连续空拍 {self._empty_cycle_streak} 次，"
                f"用户连续无回复 {self._no_reply_streak} 次），下次定时延迟 {next_delay:.1f}s"
            )
            if on_cycle_done:
                try:
                    on_cycle_done(1, "")
                except Exception as _exc:
                    logger.debug("[Pet] on_cycle_done 回调异常: %s", _exc)
            return ""

        self._empty_cycle_streak = 0
        if is_user_turn:
            self._no_reply_streak = 0

        # 重复护栏（主动思考）：与库内最近一条助手回复完全相同（忽略 <say> 与空白差异）→ 跳过上报
        if not is_user_turn:
            from modules.desktop_pet.pet_context_mixin import PetContextMixin
            same_as_db_last = False
            try:
                from modules.desktop_pet.store import PetStore
                same_as_db_last = PetContextMixin._last_assistant_same_as(None, answer, PetStore.get_instance())
            except (sqlite3.Error, ImportError, OSError):
                same_as_db_last = False
            if same_as_db_last:
                logger.info("[Pet] 本轮主动思考答案与上一条重复，跳过上报")
                self.compute_next_delay(cfg, consume_extra_sleep=True)
                if on_cycle_done:
                    try:
                        on_cycle_done(1, "")
                    except Exception as _exc:
                        logger.debug("[Pet] on_cycle_done 回调异常: %s", _exc)
                return ""

        self.compute_next_delay(cfg, consume_extra_sleep=True)
        if on_message:
            on_message(answer)
        elif on_token:
            # 仅当外部未挂 on_message（独立调用 CustomLoop）时补发，避免与 pet_engine.on_message 双重发射
            on_token("\x00ROUND_DONE\x00")
        if on_cycle_done:
            try:
                on_cycle_done(1, answer)
            except Exception as _exc:
                logger.debug("[Pet] on_cycle_done 回调异常: %s", _exc)
        logger.info(f"[Pet] Custom 单轮思考完成 (input_len={len(text)}, reply_len={len(answer)})")
        # @link:block PetEmit = Emit
        return answer

    @staticmethod
    def _capture_watch_frame():
        """抓取低分辨率当前帧（优先复用共享 ScreenCaptureKit 单实例，失败回落 capture_screen_bytes）；含隐私守卫。"""
        try:
            import io
            from PIL import Image
            from modules.desktop_pet.skydive_runtime.native_capture import get_shared_sck_stream
            from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard
            from modules.desktop_pet.skydive_runtime.vision_stream import _get_active_window_tuple

            win = _get_active_window_tuple()
            if win is None or not PrivacyAndRiskGuard().check_window(win).allowed:
                return None

            sck = get_shared_sck_stream()
            if sck is not None and sck.running:
                pkt = sck.get_latest_frame(max_age_s=1.2)
                if pkt is not None and pkt.image is not None:
                    win_after = _get_active_window_tuple()
                    if win_after is not None and win_after == win:
                        return pkt.image.convert("RGB")
            from utils.screen_capture import capture_screen_bytes

            raw = capture_screen_bytes(max_width=640)
            if not raw:
                return None
            win_after = _get_active_window_tuple()
            if win_after is None or win_after != win or not PrivacyAndRiskGuard().check_window(win_after).allowed:
                return None
            return Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception:
            return None

    async def _wait_with_screen_watch(
        self,
        wait: float,
        *,
        cfg: Optional[Dict] = None,
        extra_sleep: float = 0.0,
        poll_interval_s: float = 0.65,
    ) -> str:
        """Skydive 风格变化驱动等待：替代盲等 30s。

        - 显式调用 sleep 工具（extra_sleep > 0）、短冷却（<= 1.2s）或关闭自主探索时，遵循隐私边界直接等待；
        - 开启自主探索且等待超过 1.2s 时，用 64×36 HSV 帧差本地持续监测画面变化：
          画面真正变化即提前唤醒并注入带时间戳的变化摘要，无变化则静默守候至上限，零额外模型调用。
        """
        c = cfg or {}
        if isinstance(wait, bool) or not math.isfinite(wait) or wait <= 0:
            return ""
        wait = min(float(wait), 86400.0)
        if isinstance(poll_interval_s, bool) or not math.isfinite(poll_interval_s):
            poll_interval_s = 0.65
        else:
            poll_interval_s = max(0.05, min(60.0, float(poll_interval_s)))
        if extra_sleep > 0 or wait <= 1.2 or not bool(c.get("self_exploration_enabled", False)):
            await asyncio.sleep(wait)
            return ""

        from modules.desktop_pet.skydive_runtime.keyframes import KeyframeSelector

        selector = KeyframeSelector(cut_threshold=0.14, integral_threshold=0.28, min_keyframe_interval_s=0.4)
        started = time.monotonic()
        deadline = started + wait
        min_settle = min(1.5, wait * 0.2)

        # 首帧作为基线
        first_img = await asyncio.to_thread(self._capture_watch_frame)
        if first_img is None:
            await asyncio.sleep(max(0.0, deadline - time.monotonic()))
            return ""
        selector.evaluate(first_img)

        if min_settle > 0:
            await asyncio.sleep(min(min_settle, max(0.0, deadline - time.monotonic())))

        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                return ""
            img = await asyncio.to_thread(self._capture_watch_frame)
            if img is not None:
                dec = selector.evaluate(img)
                if dec.accepted and dec.reason != "first_frame":
                    elapsed = round(time.monotonic() - started, 1)
                    ts = time.strftime("%H:%M:%S", time.localtime())
                    logger.info(
                        f"[Pet] 检测到屏幕画面变化 (Δ={dec.score:.3f}, 耗时 {elapsed}s < 上限 {wait:.1f}s)，提前唤醒"
                    )
                    return (
                        f"（[t={ts}] 桌面画面发生变化，变化强度 {dec.score:.2f}，距上次观察 {elapsed}s。"
                        "请结合最新画面判断：有值得搭话或需要协助的变化再开口，否则保持沉默继续观察。）"
                    )
            await asyncio.sleep(min(poll_interval_s, max(0.05, deadline - time.monotonic())))

    # @link:block FnModulesDesktopPetReactLoopResolveContextBudget_71a101 = Structure
    @staticmethod
    def _resolve_context_budget(cfg: Optional[Dict] = None) -> int:
        """按模型端点动态计算上下文字符预算：云端大上下文模型放宽至 120k–240k 字符，本地小模型维持 20k。"""
        api_url = str((cfg or {}).get("api_url") or "").strip().lower()
        is_local = (
            not api_url
            or "127.0.0.1" in api_url
            or "localhost" in api_url
            or "0.0.0.0" in api_url
        )
        if is_local:
            return 20000
        try:
            from config.settings import settings
            ctx_tokens = int(
                getattr(settings, "LARGE_MODEL_CONTEXT_LENGTH", 0)
                or getattr(settings, "CONTEXT_WINDOW_SIZE", 0)
                or 128000
            )
        except (ImportError, TypeError, ValueError, KeyError, AttributeError):
            ctx_tokens = 128000
        # 保守按 ~0.6 倍窗口且封顶 240k 字符，既容纳 30+ 工具 schema 与长历史，又防止失控膨胀
        return max(80000, min(int(ctx_tokens * 0.6), 240000))

    # @link:block FnModulesDesktopPetReactLoopTrimMessagesToBudget_71a102 = Structure
    @staticmethod
    def _trim_messages_to_budget(messages: list, *, budget_chars: int, extra_chars: int = 0) -> int:
        """超预算时原地丢弃最旧的非 system 历史消息（成对丢弃 assistant(tool_calls) 与其后的 tool 消息，防 400）。"""
        dropped = 0
        while len(messages) > 2:
            total = extra_chars + sum(len(getattr(m, "content", "") or "") for m in messages)
            if total <= budget_chars:
                break
            drop_idx = next(
                (i for i in range(len(messages) - 1) if getattr(messages[i], "role", "") != "system"),
                None,
            )
            if drop_idx is None:
                break
            removed = messages.pop(drop_idx)
            dropped += 1
            # 若移除的是带 tool_calls 的 assistant，则连带移除其后紧邻的 role="tool" 观察消息，防止孤立 tool 触发 HTTP 400
            if getattr(removed, "role", "") == "assistant" and getattr(removed, "tool_calls", None):
                while drop_idx < len(messages) - 1 and getattr(messages[drop_idx], "role", "") == "tool":
                    messages.pop(drop_idx)
                    dropped += 1
            # 防御：若当前最早的非 system 消息是孤立的 role="tool"，一并清理
            while drop_idx < len(messages) - 1 and getattr(messages[drop_idx], "role", "") == "tool":
                messages.pop(drop_idx)
                dropped += 1
        return dropped

    @staticmethod
    def _context_overflow(messages, budget_chars: int = 20000, extra_chars: int = 0) -> bool:
        """上下文预算：对话累计字符数 + 额外开销（tools schema）粗估超限即停

        20000 字符≈13000 token（中文 1.5 token/字），适配 DeepSeek 等大上下文 API。
        本地 8k 小模型场景可调小。schema 不随轮次增长，只计一次。
        """
        total = extra_chars
        for m in messages:
            total += len(getattr(m, "content", "") or "")
        return total > budget_chars

    # ── 观察（工具结果归一化，进入下一轮思考） ──

# @link:block FnModulesDesktopPetReactLoopObserve_348227 = Structure
    @staticmethod
    def _observe(raw: str, max_chars: int = 800) -> str:
        """观察：截断/归一化工具结果，控制上下文占用"""
        raw = (raw or "").strip()
        if len(raw) > max_chars:
            raw = raw[:max_chars] + "…"
        return raw

    # ── 思考（单轮） ──

# @link:block FnModulesDesktopPetReactLoopThink_b1bd96 = Structure
    async def _think(
        self,
        engine: "PetEngine",
        messages: list,
        max_tokens: int,
        round_idx: int,
        obs: str,
        on_token: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        tools: Optional[list] = None,
    ) -> Dict:
        msgs = list(messages)
        try:
            exploration_on = CustomLoop._exploration_enabled(engine.config)
        except Exception:
            exploration_on = False
        # spark 等本地服务器对「assistant 结尾续写」返回空；持续循环每轮思考后
        # messages 以 assistant 产出结尾，补一条弱引导 user 消息触发本轮生成。
        # 注意：role="tool" 结尾时模型必须继续消化工具结果，绝不可插入自言自语提示。
        if msgs and getattr(msgs[-1], "role", "") == "assistant":
            from infra.model.base_model import ChatMessage
            if exploration_on:
                guide = (
                    "（主人这会儿没说话。你可以顺着刚才的思绪和当前氛围判断要不要开口；"
                    "或者去看看用户的电脑都有什么东西，亦或探索搜索自己喜欢的东西。"
                    "有共鸣或想调侃就用 <say>…</say> 轻声搭话，没必要打扰就保持沉默，不要输出内心独白。）"
                )
            else:
                guide = (
                    "（主人这会儿没说话。你可以顺着刚才的思绪和当前氛围判断要不要开口；"
                    "不要主动查看屏幕、本地文件或搜索网络。有共鸣或想调侃就用 <say>…</say> "
                    "轻声搭话，没必要打扰就保持沉默，不要输出内心独白。）"
                )
            msgs = msgs + [ChatMessage(role="user", content=guide)]
        if obs:
            # 观察已由 run() 回填进 messages（原生 role=tool / 文本 user【工具观察】）；
            # 这里只在两者都缺失时补一条，避免重复
            recent = messages[-2:] if len(messages) >= 2 else messages
            has_tool = any(getattr(m, "role", "") == "tool" for m in recent)
            has_obs_text = any("【工具观察】" in (getattr(m, "content", "") or "") for m in recent)
            if not has_tool and not has_obs_text:
                msgs.append(_tool_message(f"【工具观察】{obs}"))
        # Skydive 同款持续多帧视觉注入（共用同一 ScreenCaptureKit 单实例）：
        # - 自主探索关闭：绝不自动截屏，并释放桌宠对共享截屏流的引用；
        # - 自主探索开启且视觉 API == 文本 API：首步附「历史对比帧 + 思考期变化帧 + 当前最新帧」，
        #   后续工具步仅在画面变化时增量附新帧；思考期间后台同步采样变化帧供下一轮使用。
        visual_inject_active = False
        if not exploration_on:
            if getattr(engine, "_sck_stream", None) is not None or getattr(engine, "_pet_rolling_visual", None) is not None:
                reset_fn = getattr(engine, "reset_continuous_visual_context", None)
                if callable(reset_fn):
                    try:
                        reset_fn()
                    except (RuntimeError, AttributeError, ValueError) as _exc:
                        logger.debug("[Pet] reset_fn 调用跳过: %s", _exc)
        elif callable(getattr(engine, "is_vision_same_as_text_api", None)):
            try:
                if engine.is_vision_same_as_text_api():
                    visual_inject_active = True
                    collect_fn = getattr(engine, "collect_continuous_visual_injection", None)
                    injected_images: list = []
                    timeline_note = ""
                    if callable(collect_fn):
                        pack = await asyncio.to_thread(collect_fn, round_idx=round_idx)
                        if isinstance(pack, dict):
                            injected_images = list(pack.get("images") or [])
                            timeline_note = str(pack.get("timeline_note") or "").strip()
                    elif round_idx == 1 and callable(getattr(engine, "capture_screen_image_dataurl", None)):
                        screen_dataurl = await asyncio.to_thread(engine.capture_screen_image_dataurl)
                        if screen_dataurl:
                            injected_images = [screen_dataurl]
                    if injected_images:
                        from infra.model.base_model import ChatMessage
                        if round_idx > 1 and msgs and getattr(msgs[-1], "role", "") == "tool":
                            msgs.append(
                                ChatMessage(
                                    role="user",
                                    content=timeline_note or "（工具执行期间桌面画面发生变化，附最新画面供继续判断。）",
                                    images=injected_images,
                                )
                            )
                        else:
                            for idx in range(len(msgs) - 1, -1, -1):
                                if getattr(msgs[idx], "role", "") == "user":
                                    target = msgs[idx]
                                    base_content = getattr(target, "content", None) or ""
                                    merged_content = (
                                        f"{base_content}\n\n{timeline_note}".strip()
                                        if timeline_note
                                        else base_content
                                    )
                                    msgs[idx] = ChatMessage(
                                        role="user",
                                        content=merged_content,
                                        name=getattr(target, "name", None),
                                        images=list(getattr(target, "images", None) or []) + injected_images,
                                    )
                                    break
            except Exception as _img_err:
                logger.debug(f"[Pet] 持续多帧视觉注入跳过: {_img_err}")
        collected: list = []

# @link:block FnModulesDesktopPetReactLoopEmitToken_ae3620 = Structure
        def _emit_token(t: str) -> None:
            collected.append(t)
            if on_token:
                on_token(t)

        # 思考期间持续采样变化帧（与 Skydive _record_frames_during_think 对齐，共用单截图实例）
        mid_think_task = None
        sample_fn = getattr(engine, "sample_mid_think_frame", None)
        if visual_inject_active and callable(sample_fn):
            import os as _os
            if not _os.environ.get("PYTEST_CURRENT_TEST") or getattr(engine, "_enable_mid_think_sampling", False):
                raw_int = getattr(engine, "_mid_think_sample_interval_s", 0.8)
                try:
                    iv_s = float(0.8 if (raw_int is None or isinstance(raw_int, bool)) else raw_int)
                    interval_s = max(0.05, min(60.0, iv_s)) if math.isfinite(iv_s) else 0.8
                except (TypeError, ValueError):
                    interval_s = 0.8

                async def _mid_think_sampler() -> None:
                    try:
                        for _ in range(4):
                            await asyncio.sleep(interval_s)
                            await asyncio.to_thread(sample_fn)
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        return

                mid_think_task = asyncio.create_task(_mid_think_sampler())

        # 正文 token 实时转发到前端（与 DirectLoop 一致），边生成边显示。
        # 若最终判定为工具调用，JSON 片段已可见但下一轮会续接同一气泡，
        # 体验远优于"等半天突然冒出一整句"。
        try:
            response = await engine.client.chat_stream(
                messages=msgs,
                max_tokens=max_tokens,
                on_token=_emit_token,
                on_reasoning=on_reasoning,
                tools=tools or None,
            )
        finally:
            if mid_think_task is not None and not mid_think_task.done():
                mid_think_task.cancel()
                try:
                    await mid_think_task
                except asyncio.CancelledError:
                    pass
                except Exception as _cancel_err:
                    logger.debug("[Pet] 取消 mid_think_task 收尾异常: %s", _cancel_err)
        raw = (response.message.content or "").strip() if response and response.message else ""
        # spark 系模型 content 恒空（输出全在 reasoning_content），兜底取之
        if not raw and response is not None and getattr(response, "message", None) is not None:
            raw = (getattr(response.message, "reasoning_content", None) or "").strip()
        if not raw:
            raw = "".join(collected)
        raw = raw.strip()
        # 清洗模型可能混入正文的 thinking 标签（qwen/deepseek 系模型偶发），
        # 避免 </think> 污染历史上下文导致后续轮次异常
        raw = re.sub(r"<think\b[^>]*>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
        raw = re.sub(r"</?think\b[^>]*>", "", raw, flags=re.IGNORECASE).strip()
        # 原生 tool_calls：客户端已流式累积（OpenAI/Anthropic 格式），完整执行本轮全部调用
        if response is not None and getattr(response.message, "tool_calls", None):
            from infra.model.base_model import ChatMessage
            raw_tcs = list(response.message.tool_calls)
            calls = []
            for tc in raw_tcs:
                params: Dict = {}
                try:
                    parsed = json.loads(tc.arguments) if tc.arguments else {}
                    if isinstance(parsed, dict):
                        params = parsed
                except (json.JSONDecodeError, TypeError, ValueError) as e:
                    logger.warning(f"[Pet] 工具参数解析失败，按空参数调用: {e}")
                    params = {}
                calls.append({"tool": tc.name, "params": params, "tool_call_id": tc.id})
            # OpenAI 兼容协议要求每个 role="tool" 必须对应 assistant.tool_calls 中的一项，
            # 否则下一轮请求会被 400 拒绝。这里完整回填全部 tool_calls 进真实历史 messages。
            messages.append(ChatMessage(
                role="assistant",
                content=raw or None,
                tool_calls=raw_tcs,
            ))
            first = calls[0]
            return {
                "tool": first["tool"],
                "params": first["params"],
                "tool_call_id": first["tool_call_id"],
                "tools": calls,
                "text": "",
            }
        if not raw:
            return {"text": ""}
        # 解析：JSON 工具调用 / [tool: name] / 纯文本
        parsed = self._parse_tool_call(raw)
        if parsed:
            # 工具轮：token 已实时转发（JSON 片段可见），下一轮续接同一气泡
            return parsed
        # 纯文本：token 已在 chat_stream 中实时转发，无需重放
        return {"text": raw}

    # ── 工具执行（独立管控：白名单 + 模板按需查询） ──

# @link:block FnModulesDesktopPetReactLoopRequiredParams_72a101 = Structure



# @link:block FnModulesDesktopPetReactLoopToolMessage_7ca9a8 = Structure
def _tool_message(content: str):
    from infra.model.base_model import ChatMessage
    return ChatMessage(role="user", content=content)


# ── 循环注册表 ──

_REGISTRY: Dict[str, Type[PetReactLoop]] = {
    DirectLoop.name: DirectLoop,
    CustomLoop.name: CustomLoop,
}


# @link:block FnModulesDesktopPetReactLoopRegisterLoop_9d993f = Structure
def register_loop(loop_cls: Type[PetReactLoop]) -> Type[PetReactLoop]:
    """注册自定义循环（用户设计好后在此挂载）"""
    _REGISTRY[loop_cls.name] = loop_cls
    return loop_cls


# @link:block FnModulesDesktopPetReactLoopBuildReactLoop_116007 = Structure
def build_react_loop(loop_type: str = "direct") -> PetReactLoop:
    """按 PetConfig.loop_type 实例化循环；未注册时回退直答"""
    cls = _REGISTRY.get(loop_type or "direct")
    if cls is None:
        logger.warning(f"[Pet] 未知循环类型 {loop_type!r}，回退 direct")
        cls = DirectLoop
    try:
        return cls()
    except Exception as e:
        logger.error(f"[Pet] 循环实例化失败 {cls.name}: {e}")
        return DirectLoop()
