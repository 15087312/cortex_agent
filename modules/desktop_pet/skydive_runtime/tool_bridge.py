"""Skydive 通用 ReAct 工具桥接器（复用 CustomLoop 白名单、内置工具与隐私边界）。

将桌宠常规 ReAct 工具调用（ToolManager + sleep + evolve_self + memory_manage 隔离镜像）
无缝接入 SkydiveOrchestrator，避免重复维护两套工具白名单与权限守卫。
"""
from __future__ import annotations

import contextvars
import json
import math
import threading
from typing import Any, Dict, List, Optional, Set

from modules.desktop_pet.react_loop import CustomLoop
from utils.logger import setup_logger

logger = setup_logger("skydive_tool_bridge")


_RUN_ALLOWED_TOOLS_CTX: contextvars.ContextVar[Optional[Set[str]]] = contextvars.ContextVar(
    "pet_run_allowed_tools",
    default=None,
)


class SkydiveToolBridge:
    """SkydiveOrchestrator 持有的常规 ReAct 工具执行适配器。"""

    def __init__(self) -> None:
        self._sleep_lock = threading.Lock()
        self._extra_sleep: float = 0.0
        self._helper = CustomLoop()

    @staticmethod
    def exploration_enabled(config: Optional[Dict[str, Any]] = None) -> bool:
        return CustomLoop._exploration_enabled(config)

    @staticmethod
    def allowed_tools(config: Optional[Dict[str, Any]] = None) -> Set[str]:
        return CustomLoop._allowed_tools(config)

    def consume_extra_sleep(self) -> float:
        """取出并清零由 sleep 工具设置的额外休眠秒数。"""
        with self._sleep_lock:
            raw = float(self._extra_sleep or 0.0)
            self._extra_sleep = 0.0
        if not math.isfinite(raw):
            return 0.0
        return max(0.0, raw)

    def handle_sleep_tool(self, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        with self._sleep_lock:
            self._helper._extra_sleep = self._extra_sleep
            msg = self._helper._handle_sleep_tool(params)
            raw = float(self._helper._extra_sleep or 0.0)
            self._extra_sleep = min(max(0.0, raw if math.isfinite(raw) else 0.0), CustomLoop.MAX_EXTRA_SLEEP_SECONDS)
            cur = self._extra_sleep
        ok = not msg.startswith("[sleep 结果] 失败") and not msg.startswith("工具 sleep 需要参数")
        return {"ok": ok, "tool": "sleep", "result": msg, "extra_sleep": cur}

    def handle_evolve_self_tool(self, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        msg = self._helper._handle_evolve_self_tool(params)
        ok = not msg.startswith("[evolve_self 结果] 失败") and not msg.startswith("工具 evolve_self 需要")
        return {"ok": ok, "tool": "evolve_self", "result": msg}

    async def execute_tool(
        self,
        tool_name: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        config: Optional[Dict[str, Any]] = None,
        max_chars: int = 800,
        allow_evolve_self: bool = True,
    ) -> Dict[str, Any]:
        """执行单个白名单工具，返回结构化结果 {ok, tool, result}。"""
        name = str(tool_name or "").strip()
        if not name:
            return {"ok": False, "tool": "", "result": "工具名为空"}
        if name.lower() == "evolve_self" and not allow_evolve_self:
            return {"ok": False, "tool": name, "result": "视觉快模型禁止直接调用 evolve_self"}

        allowed = self.allowed_tools(config)
        if name not in allowed:
            return {
                "ok": False,
                "tool": name,
                "result": f"工具 {name} 不可用（未在桌宠白名单内或自主探索已关闭）",
            }

        # fail-closed 运行期二次校验：自主探索关闭时绝不放行探索类工具
        if name in CustomLoop.EXPLORATION_TOOLS and not self.exploration_enabled(config):
            return {
                "ok": False,
                "tool": name,
                "result": f"工具 {name} 不可用（自主探索已关闭）",
            }

        safe_params = dict(params) if isinstance(params, dict) else {}
        if name == "sleep":
            return self.handle_sleep_tool(safe_params)
        if name == "evolve_self":
            return self.handle_evolve_self_tool(safe_params)

        try:
            from infra.tool_manager.tool_manager import ToolManager

            tm = ToolManager()
            info = tm.get_tool_info(name)
            if info is None:
                available = tm.list_available_tools()
                if name not in available:
                    return {"ok": False, "tool": name, "result": f"工具 {name} 不存在"}
                info = available[name]
            spec = info.get("params") if isinstance(info, dict) else {}
            spec = spec or {}

            if name == "memory_manage":
                # 强制隔离在桌宠命名空间，防止提示词注入越权读写主库
                safe_params["scope"] = "pet"
                for key, meta in spec.items():
                    if key not in ("action", "scope"):
                        if isinstance(meta, dict) and meta.get("type") in ("integer", "number", "boolean", "array", "object"):
                            continue
                        safe_params.setdefault(key, "")

            required = CustomLoop._required_params(name, spec)
            missing = [k for k in required if k not in safe_params or safe_params[k] is None or safe_params[k] == ""]
            if missing:
                hint = json.dumps(spec, ensure_ascii=False)[:240]
                return {
                    "ok": False,
                    "tool": name,
                    "result": (
                        f"工具 {name} 需要参数：{', '.join(missing)}。"
                        f"参数说明：{hint}。请把 {', '.join(missing)} 补进 params 再调用。"
                    ),
                }

            pet_meta = {"_caller_context": {"caller_tier": "pet", "caller_role": "pet", "scope": "pet", "source": "skydive_tool_bridge"}}
            try:
                raw = await tm.call_tool(name, safe_params, caller_role="pet", metadata=pet_meta)
            except TypeError:
                raw = await tm.call_tool(name, safe_params, caller_role="pet")
            if name == "memory_manage" and safe_params.get("action") == "remember":
                CustomLoop._mirror_remembered_fact(safe_params, raw)
            formatted = CustomLoop._fmt_result(name, raw, max_chars=max_chars)
            if isinstance(raw, dict) and "success" in raw:
                ok = bool(raw.get("success"))
            else:
                ok = not (
                    formatted.startswith(f"[{name} 结果] 失败")
                    or formatted.startswith(f"工具 {name} 执行失败")
                    or formatted.startswith(f"工具 {name} 不存在")
                )
            return {"ok": ok, "tool": name, "result": formatted}
        except Exception as exc:
            logger.error(f"[SkydiveToolBridge] 工具 {name} 执行失败: {exc}")
            return {"ok": False, "tool": name, "result": f"工具 {name} 执行失败（{type(exc).__name__}）"}

    def tool_listing(self, config: Optional[Dict[str, Any]] = None) -> str:
        tok = _RUN_ALLOWED_TOOLS_CTX.set(self.allowed_tools(config))
        try:
            return CustomLoop._tool_listing()
        finally:
            _RUN_ALLOWED_TOOLS_CTX.reset(tok)

    def native_tools(self, config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        tok = _RUN_ALLOWED_TOOLS_CTX.set(self.allowed_tools(config))
        try:
            return CustomLoop._native_tools()
        finally:
            _RUN_ALLOWED_TOOLS_CTX.reset(tok)

    @staticmethod
    def idle_backoff_mult(empty_streak: int, cap: float = CustomLoop.IDLE_BACKOFF_MAX_DEFAULT) -> float:
        try:
            eff_cap = max(1.0, float(cap))
        except (TypeError, ValueError):
            eff_cap = float(CustomLoop.IDLE_BACKOFF_MAX_DEFAULT)
        if not math.isfinite(eff_cap):
            eff_cap = float(CustomLoop.IDLE_BACKOFF_MAX_DEFAULT)
        return CustomLoop._idle_backoff_mult(empty_streak, eff_cap)
