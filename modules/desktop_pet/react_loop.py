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
import json
import math
import re
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Type

from utils.logger import setup_logger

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
        max_tokens = max(1, int(cfg.get("max_output_tokens") or 512))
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
            logger.info(f"[Pet] 对话: {text[:40]} → {reply[:40]}")
        return reply


class CustomLoop(PetReactLoop):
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
        cap = max(1.0, float(cap))
        # 指数先钉顶再取幂：2.0**1024 会 OverflowError（先乘后 min 挡不住），
        # 永不终止循环下空拍计数无上界，必须防溢出。2^60 已远超任何倍率上限。
        exp = min(max(0, int(empty_streak)), 60)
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
        # 桌宠自主节奏控制与自我演化（追加习惯/人设/可见记忆）与给主人发邮件
        "sleep", "evolve_self", "send_owner_email",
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
    }

    # 单次额外休眠上限（秒），避免模型输出异常大值导致桌宠长期无响应
    MAX_EXTRA_SLEEP_SECONDS = 3600.0

    _TOOL_JSON_RE = re.compile(r"\{\s*\"tool\"\s*:\s*\"([^\"}]+)\"", re.S)
    _TOOL_BRACKET_RE = re.compile(r"\[tool\s*:\s*([A-Za-z0-9_\-]+)\s*\]", re.I)

# @link:block FnModulesDesktopPetReactLoopInit_d77142 = Structure
    def __init__(self):
        self._last_think_end = 0.0  # 上次思考结束时刻（跨 chat 生效）
        # 用户连续无回复计数：用户说了话、本轮却没产出任何回复 → +1；
        # 一旦回复用户 → 复位 0。退避倍率按这个计数增长（空拍不再计入）。
        self._no_reply_streak = 0
        # 桌宠自主决定的额外休眠秒数（叠加在用户设置的 min_think_interval 之上，每轮消费一次）
        self._extra_sleep = 0.0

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
    ) -> str:
        cfg = engine.config

        # @link:block PetThrottle = Throttle
        interval = float(cfg.get("min_think_interval") or 0)
        # 空拍退避上限（倍率）：配置项 idle_backoff_max，≥1；1 = 关闭退避
        try:
            backoff_cap = max(1.0, float(cfg.get("idle_backoff_max") or 1))
        except (TypeError, ValueError):
            backoff_cap = float(self.IDLE_BACKOFF_MAX_DEFAULT)
        tools_enabled = bool(cfg.get("tools_enabled", True))
        # max_loop_rounds=0（默认）= 持续思考循环：每次思考之后再次思考，
        # 直到被外部停止（SSE 断开/取消）、上下文接近 8k 上限。
        # 空输出不终止循环，触发空拍退避（×2/×4/… 封顶 idle_backoff_max）后继续等待新想法。
        rounds = int(cfg.get("max_loop_rounds") or 0)
        max_tokens = max(1, int(cfg.get("max_output_tokens") or 512))

        # 2. 上下文：人设 + 历史(8) + 独立记忆/感知 + 用户输入
        context = await engine.build_context(text)
        combined = "\n\n".join(x for x in [context, extra_system] if x)
        messages = engine.build_messages(text, extra_system=combined)
        # 工具描述：优先完整 OpenAI tools 数组（原生协议）；
        # 文本清单始终注入（兜底格式说明）：spark 等本地模型不支持原生 tool_calls，
        # 必须靠文本格式 {"tool":"名","params":{}} 触发；支持原生的模型两边都能用。
        allowed = self._allowed_tools(cfg)
        self.__class__._run_allowed_tools = allowed
        native_tools = self._native_tools() if tools_enabled else []
        if tools_enabled:
            listing = self._tool_listing()
            if listing:
                messages.append(_tool_message(listing))

        # 3. 整轮循环：一轮完整 ReAct → 轮间计时 → 下一轮 ReAct……
        # max_loop_rounds=0（默认）= 无限轮，直到外部停止/上下文满/内容重复。
        # 空轮（无产出）不终止，触发空拍退避后继续。
        parts: list = []
        is_user_turn = bool((text or "").strip())
        # 用户主动发消息时清除上轮残留的自主额外休眠，保证及时响应
        if is_user_turn:
            self._extra_sleep = 0.0
        budget_chars = self._resolve_context_budget(cfg)
        tools_chars = len(json.dumps(native_tools, ensure_ascii=False)) if native_tools else 0
        cycle = 0
        empty_cycle_streak = 0
        backoff = self._idle_backoff_mult(self._no_reply_streak, backoff_cap)
        while True:
            cycle += 1
            if rounds and cycle > rounds:
                logger.info(f"[Pet] 达到 max_loop_rounds={rounds}，停止思考循环")
                break
            if self._context_overflow(messages, budget_chars=budget_chars, extra_chars=tools_chars):
                # 先尝试裁剪最老的非系统历史，避免长对话反复卡死在首轮退出
                self._trim_messages_to_budget(messages, budget_chars=budget_chars, extra_chars=tools_chars)
            if self._context_overflow(messages, budget_chars=budget_chars, extra_chars=tools_chars):
                total_chars = tools_chars + sum(len(getattr(m, "content", "") or "") for m in messages)
                logger.info(f"[Pet] 上下文超预算 ({total_chars} > {budget_chars} chars)，停止思考循环")
                break
            # 轮间计时：保留永久持续思考节律，从上轮「结束」起算等待时长；
            # 连续空拍同样参与退避，即使 interval=0 也有 1s 地板，避免无休眠热循环烧 API。
            extra_sleep = max(0.0, float(getattr(self, "_extra_sleep", 0.0) or 0.0))
            self._extra_sleep = 0.0
            eff_streak = max(self._no_reply_streak, empty_cycle_streak)
            backoff = self._idle_backoff_mult(eff_streak, backoff_cap)
            if interval > 0 or backoff > 1 or extra_sleep > 0 or empty_cycle_streak > 0:
                base = interval if interval > 0 else (1.0 if (backoff > 1 or empty_cycle_streak > 0) else 0.0)
                if self._last_think_end > 0:
                    wait = self._last_think_end + base * backoff + extra_sleep - time.time()
                else:
                    wait = extra_sleep
                if wait > 0:
                    label = f"退避×{backoff:g}" if backoff > 1 else "正常"
                    if extra_sleep > 0:
                        label = f"{label} + 桌宠自主休眠 {extra_sleep:g}s"
                    logger.info(f"[Pet] 轮间等待（{label}），{wait:.1f}s 后开始第{cycle}轮")
                    if on_token:
                        on_token("\x00SLEEP\x00" + json.dumps(
                            {"sleeping": True, "seconds": round(wait, 1), "reason": label},
                            ensure_ascii=False,
                        ))
                    try:
                        await asyncio.sleep(wait)
                    finally:
                        if on_token:
                            on_token("\x00SLEEP\x00" + json.dumps({"sleeping": False, "seconds": 0}, ensure_ascii=False))
            # 一轮完整 ReAct（内含 think→tool→observe 微循环，无等待）
            answer = await self._react_cycle(
                engine, messages, max_tokens, native_tools, tools_enabled,
                on_token, on_reasoning, on_message, allowed_tools=allowed, on_tool=on_tool,
                budget_chars=budget_chars,
            )
            self._last_think_end = time.time()
            if not answer:
                empty_cycle_streak += 1
                logger.info(
                    f"[Pet] 第{cycle}轮无产出（本轮先不说，连续空拍 {empty_cycle_streak} 次），"
                    f"当前用户连续无回复 {self._no_reply_streak} 次"
                )
                continue
            empty_cycle_streak = 0
            # 重复护栏：与上一轮答案完全相同 → 模型陷入复述，终止
            if parts and answer == parts[-1]:
                logger.info("[Pet] 本轮答案与上一轮重复，停止思考循环")
                break
            parts.append(answer)
            if on_message:
                on_message(answer)
            elif on_token:
                # 仅当外部未挂 on_message（独立调用 CustomLoop）时补发，避免与 pet_engine.on_message 双重发射
                on_token("\x00ROUND_DONE\x00")
        # 用户回合结算：这轮用户说话，究竟有没有被回应 → 决定下一轮的退避倍率。
        # 注意「有没有回复」以整轮是否有产出判定，而不是单次空拍。
        if is_user_turn:
            if parts:
                self._no_reply_streak = 0
            else:
                self._no_reply_streak += 1
                logger.info(
                    f"[Pet] 用户本轮未得到回复（连续 {self._no_reply_streak} 次），"
                    f"下次轮间等待 ×{self._idle_backoff_mult(self._no_reply_streak, backoff_cap):g}"
                )
        # 汇总全部轮次产出（落库由 engine 层 on_message 通道完成，见 PetPersist）
        reply = "\n".join(parts)
        if reply:
            logger.info(f"[Pet] Custom 循环完成: {text[:30]} → {reply[:60]}")
        # @link:block PetEmit = Emit
        return reply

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
        except Exception:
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
        # 同 API 多模态直传：仅在「自主探索开启」且视觉 API 与桌宠当前文本 API 一致时，
        # 在本轮首步将当前屏幕按标准多模态格式随 user 消息一并发送（不额外调独立视觉模型）；
        # 关闭自主探索时绝不自动截屏；视觉 API 不一致时也不截屏，除非模型调用已放行的工具。
        if round_idx == 1 and exploration_on and callable(getattr(engine, "is_vision_same_as_text_api", None)):
            try:
                if engine.is_vision_same_as_text_api():
                    screen_dataurl = await asyncio.to_thread(engine.capture_screen_image_dataurl)
                    if screen_dataurl:
                        from infra.model.base_model import ChatMessage
                        for idx in range(len(msgs) - 1, -1, -1):
                            if getattr(msgs[idx], "role", "") == "user":
                                target = msgs[idx]
                                msgs[idx] = ChatMessage(
                                    role="user",
                                    content=getattr(target, "content", None),
                                    name=getattr(target, "name", None),
                                    images=list(getattr(target, "images", None) or []) + [screen_dataurl],
                                )
                                break
            except Exception as _img_err:
                logger.debug(f"[Pet] 同 API 多模态附图跳过: {_img_err}")
        collected: list = []

# @link:block FnModulesDesktopPetReactLoopEmitToken_ae3620 = Structure
        def _emit_token(t: str) -> None:
            collected.append(t)
            if on_token:
                on_token(t)

        # 正文 token 实时转发到前端（与 DirectLoop 一致），边生成边显示。
        # 若最终判定为工具调用，JSON 片段已可见但下一轮会续接同一气泡，
        # 体验远优于"等半天突然冒出一整句"。
        response = await engine.client.chat_stream(
            messages=msgs,
            max_tokens=max_tokens,
            on_token=_emit_token,
            on_reasoning=on_reasoning,
            tools=tools or None,
        )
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
                except Exception as e:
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
    @staticmethod
    def _required_params(tool_name: str, spec: Dict[str, Any]) -> list:
        """精确识别必填参数（优先查注册函数 inspect.signature，避免把可选参数误判为缺失）。"""
        if not spec:
            return []
        try:
            import inspect
            from infra.tool_manager.tool_registry import ToolRegistry

            func = ToolRegistry.get_func(tool_name)
            if callable(func):
                sig = inspect.signature(func)
                req = []
                for k in spec:
                    p = sig.parameters.get(k)
                    if p is None:
                        continue
                    if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                        continue
                    if p.default is inspect.Parameter.empty:
                        req.append(k)
                return req
        except Exception:
            pass

        # 回退（无 Python 函数签名，如 MCP 工具或单测 mock）：按 schema / 描述判断
        req_fb = []
        for k, v in spec.items():
            if isinstance(v, dict):
                if v.get("required") is True:
                    req_fb.append(k)
                elif v.get("required") is False:
                    continue
                else:
                    desc = str(v.get("description") or "").lower()
                    if not any(tok in desc for tok in ("可选", "optional", "默认", "default")):
                        req_fb.append(k)
            else:
                desc = str(v or "").lower()
                if not any(tok in desc for tok in ("可选", "optional", "默认", "default")):
                    req_fb.append(k)
        return req_fb

# @link:block FnModulesDesktopPetReactLoopRunTool_a28be5 = Structure
    async def _run_tool(self, engine: "PetEngine", tool_name: str, params: Optional[Dict], max_chars: int = 800) -> str:
        try:
            # 运行期二次校验：即使用户在持续思考途中关闭自主探索，
            # 本轮已经拿到 allowed 集合也不能再执行探索类工具（fail-closed）。
            if tool_name in self.EXPLORATION_TOOLS:
                try:
                    if not self._exploration_enabled(engine.config):
                        return f"工具 {tool_name} 不可用（自主探索已关闭）"
                except Exception:
                    return f"工具 {tool_name} 不可用（自主探索状态读取失败）"
            safe_params = dict(params) if isinstance(params, dict) else {}
            if tool_name == "sleep":
                return self._handle_sleep_tool(safe_params)
            if tool_name == "evolve_self":
                return self._handle_evolve_self_tool(safe_params)
            from infra.tool_manager.tool_manager import ToolManager
            tm = ToolManager()
            info = tm.get_tool_info(tool_name)
            if info is None:
                available = tm.list_available_tools()
                if tool_name not in available:
                    return f"工具 {tool_name} 不存在"
                info = available[tool_name]
            spec = info.get("params") if isinstance(info, dict) else {}
            spec = spec or {}
            params = safe_params
            if tool_name == "memory_manage":
                # 强制隔离在桌宠命名空间，防止提示词注入传 scope="global" 越权读写主库
                params["scope"] = "pet"
                for key in spec:
                    if key not in ("action", "scope"):
                        params.setdefault(key, "")
            # 仅校验真正的必填参数，不再把可选参数误判为缺失
            required = self._required_params(tool_name, spec)
            missing = [k for k in required if k not in params or params[k] is None or params[k] == ""]
            if missing:
                hint = json.dumps(spec, ensure_ascii=False)[:240]
                return (
                    f"工具 {tool_name} 需要参数：{', '.join(missing)}。"
                    f"参数说明：{hint}。请把 {', '.join(missing)} 补进 params 再调用。"
                )
            result = await tm.call_tool(tool_name, params, caller_role="pet")
            if tool_name == "memory_manage" and params.get("action") == "remember":
                self._mirror_remembered_fact(params, result)
            return self._fmt_result(tool_name, result, max_chars=max_chars)
        except Exception as e:
            logger.error(f"[Pet] 工具 {tool_name} 执行失败: {e}")
            return f"工具 {tool_name} 执行失败：{e}"

# @link:block FnModulesDesktopPetReactLoopMirrorRememberedFact_72a102 = Structure
    @staticmethod
    def _mirror_remembered_fact(params: Dict[str, Any], result: Any) -> None:
        """将 memory_manage(remember) 写入的事实镜像到 PetStore.pet_memory，使前端“记忆”页同步可见。"""
        try:
            if not (isinstance(result, dict) and result.get("success")):
                return
            fact = str(params.get("fact") or "").strip()
            lesson = str(params.get("lesson") or "").strip()
            summary = f"{fact}（经验：{lesson}）" if (fact and lesson) else (fact or lesson)
            summary = summary[:200]
            if not summary:
                return
            from modules.desktop_pet.store import PetStore

            store = PetStore.get_instance()
            existing = [str(m.get("text") or "").strip() for m in store.list_memory(limit=50)]
            if summary not in existing:
                store.add_memory("fact", summary)
        except Exception as e:
            logger.debug(f"[Pet] 镜像记忆到 pet_memory 失败 (非致命): {e}")

# @link:block FnModulesDesktopPetReactLoopHandleEvolveSelfTool_72a103 = Structure
    def _handle_evolve_self_tool(self, params: Optional[Dict]) -> str:
        """桌宠自主成长：安全追加人设特点/习惯，或写入桌宠记忆本（前端记忆页立即可见）。"""
        params = params or {}
        action = str(params.get("action") or "").strip().lower()
        content = str(params.get("content") or "").strip()
        valid_actions = ("add_habit", "add_preference", "add_fact", "add_event", "append_persona")
        if action not in valid_actions or not content:
            return (
                f"工具 evolve_self 需要合法的 action（{'/'.join(valid_actions)}）与非空 content。"
                "示例：{\"action\":\"add_habit\",\"content\":\"主人深夜写代码时我先安静观察再轻声提醒休息\"}"
            )
        content = content.replace("\r", " ").replace("\n", " ").strip()[:120]

        from modules.desktop_pet.store import PetStore

        store = PetStore.get_instance()
        pid = store.get_active_persona_id()

        if action == "append_persona":
            persona = store.get_persona(pid)
            if not persona:
                return "[evolve_self 结果] 失败：未找到当前人设"
            cur_prompt = str(persona.get("prompt") or "")
            marker = "\n\n【自主成长与习惯】\n"
            line = f"- {content}"
            if content in cur_prompt:
                return f"[evolve_self 结果] 当前人设已包含相似设定，无需重复追加：{content}"
            if marker in cur_prompt:
                base, growth = cur_prompt.split(marker, 1)
                growth_lines = [ln for ln in growth.splitlines() if ln.strip()]
                growth_lines.append(line)
                while len("\n".join(growth_lines)) > 800 and len(growth_lines) > 1:
                    growth_lines.pop(0)
                new_prompt = base + marker + "\n".join(growth_lines)
            else:
                new_prompt = cur_prompt.rstrip() + marker + line
            store.update_persona(pid, {"prompt": new_prompt})
            logger.info(f"[Pet] 桌宠自主追加人设 (persona_id={pid}): {content}")
            return f"[evolve_self 结果] 已安全追加到当前人设【自主成长与习惯】（下一轮立即生效）：{content}"

        kind_map = {
            "add_habit": ("preference", f"【习惯】{content}"),
            "add_preference": ("preference", content),
            "add_fact": ("fact", content),
            "add_event": ("event", content),
        }
        kind, text = kind_map[action]
        existing = [str(m.get("text") or "").strip() for m in store.list_memory(limit=50, persona_id=pid)]
        if text in existing:
            return f"[evolve_self 结果] 记忆本中已存在相同记录：{text}"
        saved = store.add_memory(kind, text, persona_id=pid)
        logger.info(f"[Pet] 桌宠自主写入记忆 (id={saved.get('id')}, kind={kind}): {text}")
        return f"[evolve_self 结果] 已记入桌宠记忆本（id={saved.get('id')}，kind={kind}，前端记忆页可见）：{text}"

# @link:block FnModulesDesktopPetReactLoopHandleSleepTool_5bc45c = Structure
    def _handle_sleep_tool(self, params: Optional[Dict]) -> str:
        """处理桌宠自主休眠工具：在用户基础思考间隔之上额外增加休眠秒数。"""
        params = params or {}
        if "seconds" not in params or params["seconds"] is None:
            return (
                "工具 sleep 需要参数：seconds。"
                "参数说明：{\"seconds\": \"额外增加的休眠秒数（0~3600），叠加在基础思考间隔之上\"}。"
                "请把 seconds 补进 params 再调用。"
            )
        try:
            sec = float(params["seconds"])
        except (TypeError, ValueError):
            return f"[sleep 结果] 失败：seconds 必须是数字（收到 {params['seconds']!r}）"
        if not math.isfinite(sec):
            return f"[sleep 结果] 失败：seconds 必须为有限数字（收到 {params['seconds']!r}）"
        if sec < 0:
            sec = 0.0
        sec = min(sec, self.MAX_EXTRA_SLEEP_SECONDS)
        current = max(0.0, float(getattr(self, "_extra_sleep", 0.0) or 0.0))
        self._extra_sleep = min(current + sec, self.MAX_EXTRA_SLEEP_SECONDS)
        reason = str(params.get("reason") or "").strip()
        reason_part = f"（原因：{reason}）" if reason else ""
        logger.info(
            f"[Pet] 桌宠决定额外休眠 +{sec:g}s（本轮累计 {self._extra_sleep:g}s）{reason_part}"
        )
        return (
            f"[sleep 结果] 已设置本轮结束后额外休眠 {sec:g} 秒"
            f"（累计额外休眠 {self._extra_sleep:g} 秒，将在用户设定的基础思考间隔之上叠加）{reason_part}。"
        )

# @link:block FnModulesDesktopPetReactLoopFmtResult_5f0ee3 = Structure
    @staticmethod
    def _fmt_result(tool_name: str, result: Dict, max_chars: int = 800) -> str:
        """工具结果截断为观察（默认 ≤800 字符，云端大上下文可放宽）"""
        try:
            if not isinstance(result, dict):
                text = str(result)
            elif result.get("success"):
                text = str(result.get("result") or result.get("data") or result)
            else:
                text = f"失败：{result.get('error') or result}"
        except Exception:
            text = str(result)
        text = (text or "").strip()
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        return f"[{tool_name} 结果] {text}"

    # ── 工具清单 / 原生 tools 数组 ──

# @link:block FnModulesDesktopPetReactLoopToolListing_86970b = Structure
    @classmethod
    def _tool_listing(cls) -> str:
        allowed = getattr(cls, "_run_allowed_tools", None) or set(cls.PET_TOOL_WHITELIST)
        try:
            from infra.tool_manager.tool_manager import ToolManager
            available = ToolManager().list_available_tools()
        except Exception as e:
            logger.warning(f"[Pet] 工具列表不可用，本轮提示词将没有任何工具: {e}")
            return ""
        if not available or not any(k in allowed for k in available):
            return ""
        merged = dict(available)
        merged.update(cls.PET_BUILTIN_TOOLS)
        lines = []
        for name in sorted(allowed):
            spec = merged.get(name)
            if not spec:
                continue
            desc = spec.get("description", "") if isinstance(spec, dict) else ""
            one_line = (desc or "").split("\n")[0][:60]
            lines.append(f"- {name}：{one_line or '无描述'}")
        if not lines:
            return ""
        return (
            "【可用工具】（桌宠独立管控，基础能力来自项目工具库）\n"
            + "\n".join(lines)
            + "\n需要调用工具时，只输出工具名，格式：{\"tool\":\"工具名\",\"params\":{...}}，"
              "params 可省略（参数说明在执行时才提供）。不需要工具时直接回答。"
        )

# @link:block FnModulesDesktopPetReactLoopNativeTools_6e45a0 = Structure
    @classmethod
    def _native_tools(cls) -> list:
        """构建完整 OpenAI tools 数组（白名单内工具，含 JSON Schema 参数）。

        工具库不可用或白名单内无任何已注册工具时返回 []（调用方降级文本协议）。
        params 已是 dict（ParamSchema/字符串混合）→ 直接作为 properties（值归一为 {type, description}）。
        """
        allowed = getattr(cls, "_run_allowed_tools", None) or set(cls.PET_TOOL_WHITELIST)
        try:
            from infra.tool_manager.tool_manager import ToolManager
            available = ToolManager().list_available_tools()
        except Exception as e:
            logger.debug(f"[Pet] 原生工具列表不可用: {e}")
            return []
        if not available or not any(k in allowed for k in available):
            return []
        merged = dict(available)
        merged.update(cls.PET_BUILTIN_TOOLS)
        tools = []
        for name in sorted(allowed):
            spec = merged.get(name)
            if not spec:
                continue
            desc = spec.get("description", "") if isinstance(spec, dict) else ""
            props = {}
            params = spec.get("params") or {} if isinstance(spec, dict) else {}
            for pname, pspec in params.items():
                if isinstance(pspec, dict):
                    prop = {k: v for k, v in pspec.items() if k in ("type", "description", "enum", "items")}
                else:
                    prop = {"type": "string", "description": str(pspec)}
                props[pname] = prop
            tools.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": (desc or "无描述").split("\n")[0][:200],
                    "parameters": {"type": "object", "properties": props},
                },
            })
        return tools

    # ── 输出解析（文本协议兑底：模型未走原生 tool_calls 时） ──

# @link:block FnModulesDesktopPetReactLoopParseToolCall_127fe8 = Structure
    def _parse_tool_call(self, raw: str) -> Optional[Dict]:
        """解析模型输出中的工具调用：只认工具名（不预置完整模板）"""
        m = self._TOOL_JSON_RE.search(raw)
        if m:
            tool = m.group(1).strip()
            params: Dict[str, Any] = {}
            try:
                obj, _ = json.JSONDecoder().raw_decode(raw[m.start():].lstrip())
                if isinstance(obj, dict):
                    raw_p = obj.get("params")
                    params = raw_p if isinstance(raw_p, dict) else {}
            except Exception as _swallowed_err:
                logger.warning(f"[_parse_tool_call] 参数解析失败，按空参数处理: {_swallowed_err}")
            return {"tool": tool, "params": params, "text": raw}
        m = self._TOOL_BRACKET_RE.search(raw)
        if m:
            return {"tool": m.group(1).strip(), "params": {}, "text": raw}
        return None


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
