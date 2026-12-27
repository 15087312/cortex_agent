"""CustomLoop 工具解析、执行与内置工具（evolve_self / sleep）Mixin。

拆分自 modules/desktop_pet/react_loop.py，由 CustomLoop 继承。
"""
from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any, Dict, Optional

from utils.logger import setup_logger

logger = setup_logger("pet_react_loop")

if TYPE_CHECKING:
    from modules.desktop_pet.pet_engine import PetEngine


class CustomLoopToolsMixin:
    """工具参数校验、执行路由、记忆镜像、内置工具与 OpenAI schema 组装能力。"""

    if TYPE_CHECKING:
        EXPLORATION_TOOLS: set
        MAX_EXTRA_SLEEP_SECONDS: float
        PET_BUILTIN_TOOLS: Dict[str, Dict[str, Any]]
        PET_TOOL_WHITELIST: set
        _TOOL_BRACKET_RE: Any
        _TOOL_JSON_RE: Any
        @staticmethod
        def _exploration_enabled(config: Optional[Dict]) -> bool: ...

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
        except (ImportError, ValueError, TypeError) as _exc:
            logger.debug("[_required_params] 反射工具签名失败: %s", _exc)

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
            if tool_name == "show_dialog":
                return self._handle_show_dialog_tool(engine, safe_params)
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
            pet_meta = {"_caller_context": {"caller_tier": "pet", "caller_role": "pet", "scope": "pet", "source": "pet_react_loop"}}
            try:
                result = await tm.call_tool(tool_name, params, caller_role="pet", metadata=pet_meta)
            except TypeError:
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
        """将 memory_manage(remember) 写入的事实镜像到 SkydivePetMemory，使前端“记忆”页同步可见。"""
        try:
            if not (isinstance(result, dict) and result.get("success")):
                return
            fact = str(params.get("fact") or "").strip()
            lesson = str(params.get("lesson") or "").strip()
            summary = f"{fact}（经验：{lesson}）" if (fact and lesson) else (fact or lesson)
            summary = summary[:200]
            if not summary:
                return
            from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
            from modules.desktop_pet.store import PetStore

            pid = PetStore.get_instance().get_active_persona_id()
            sm = SkydivePetMemory.get_instance()
            existing = [str(m.get("text") or "").strip() for m in sm.list_facts(persona_id=pid, limit=50)]
            if summary not in existing:
                sm.add_fact(pid, "fact", summary)
        except Exception as e:
            logger.debug(f"[Pet] 镜像记忆到 SkydivePetMemory 失败 (非致命): {e}")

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
            updated = store.update_persona(pid, {"prompt": new_prompt})
            if updated is None:
                return "[evolve_self 结果] 失败：人设更新失败（可能已被删除或并发冲突）"
            logger.info(f"[Pet] 桌宠自主追加人设 (persona_id={pid}): {content}")
            return f"[evolve_self 结果] 已安全追加到当前人设【自主成长与习惯】（下一轮立即生效）：{content}"

        kind_map = {
            "add_habit": ("preference", f"【习惯】{content}"),
            "add_preference": ("preference", content),
            "add_fact": ("fact", content),
            "add_event": ("event", content),
        }
        kind, text = kind_map[action]
        from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory

        sm = SkydivePetMemory.get_instance()
        existing = [str(m.get("text") or "").strip() for m in sm.list_facts(persona_id=pid, limit=50)]
        if text in existing:
            return f"[evolve_self 结果] 记忆本中已存在相同记录：{text}"
        saved = sm.add_fact(pid, kind, text)
        saved_id = saved.get("id") if isinstance(saved, dict) else None
        logger.info(f"[Pet] 桌宠自主写入 Skydive 记忆 (id={saved_id}, kind={kind}): {text}")
        return f"[evolve_self 结果] 已记入桌宠 Skydive 记忆本（id={saved_id}，kind={kind}，前端记忆页可见）：{text}"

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
        raw_sec = params["seconds"]
        if isinstance(raw_sec, bool):
            return f"[sleep 结果] 失败：seconds 必须是数字（收到 {raw_sec!r}）"
        try:
            sec = float(raw_sec)
        except (TypeError, ValueError):
            return f"[sleep 结果] 失败：seconds 必须是数字（收到 {raw_sec!r}）"
        if not math.isfinite(sec):
            return f"[sleep 结果] 失败：seconds 必须为有限数字（收到 {raw_sec!r}）"
        if sec < 0:
            sec = 0.0
        sec = min(sec, self.MAX_EXTRA_SLEEP_SECONDS)
        try:
            cur_raw = float(getattr(self, "_extra_sleep", 0.0) or 0.0)
            current = max(0.0, cur_raw) if math.isfinite(cur_raw) else 0.0
        except (TypeError, ValueError):
            current = 0.0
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

    def _handle_show_dialog_tool(self, engine: Optional["PetEngine"], params: Optional[Dict]) -> str:
        """处理桌宠主动弹出/收起顶层毛玻璃对话框工具（广播至桌面覆盖层 SSE，不抢占用户输入焦点）。"""
        params = params or {}
        mode = str(params.get("mode") or "show").strip().lower()
        if mode not in ("show", "hide"):
            mode = "show"
        text = str(params.get("text") or "").replace("\r", " ").replace("\n", " ").strip()[:300]
        raw_ttl = params.get("ttl_ms", 8000)
        if raw_ttl is None:
            ttl_ms = 8000
        elif isinstance(raw_ttl, bool):
            ttl_ms = 0
        else:
            try:
                f_ttl = float(raw_ttl)
                ttl_val = int(round(f_ttl)) if math.isfinite(f_ttl) else 8000
            except (TypeError, ValueError, OverflowError):
                ttl_val = 8000
            ttl_ms = 0 if ttl_val <= 0 else max(1000, min(60000, ttl_val))

        from modules.desktop_pet.skydive_runtime.session import OverlayCommand, get_session_manager

        mgr = get_session_manager()
        if mode == "hide":
            cmd = OverlayCommand(kind="dialog_hide", payload={"source": "desktop_pet"}, ttl_ms=0)
            mgr.broadcast_overlay(cmd.to_dict())
            logger.info("[Pet] 桌宠调用 show_dialog(hide) 收起桌宠浅色文字弹窗")
            return "[show_dialog 结果] 已收起桌宠文字弹窗。"

        if text:
            cmd = OverlayCommand(
                kind="dialog_message",
                payload={"text": text, "sticky": ttl_ms == 0, "source": "desktop_pet"},
                ttl_ms=ttl_ms,
            )
            mgr.broadcast_overlay(cmd.to_dict())
            ttl_desc = "常驻显示" if ttl_ms == 0 else f"约 {ttl_ms / 1000.0:g} 秒后自动淡出"
            logger.info("[Pet] 桌宠调用 show_dialog 弹出桌宠浅雾蓝文字弹窗到最上层 (%s): %s", ttl_desc, text)
            return f"[show_dialog 结果] 已将桌宠文字弹窗弹出到最上层让用户看见（{ttl_desc}）：{text}"

        cmd = OverlayCommand(
            kind="dialog_show",
            payload={"source": "desktop_pet"},
            ttl_ms=ttl_ms,
        )
        mgr.broadcast_overlay(cmd.to_dict())
        logger.info("[Pet] 桌宠调用 show_dialog 弹出空毛玻璃对话框到最上层")
        return "[show_dialog 结果] 已将毛玻璃对话框弹出到最上层让用户看见。"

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
        from modules.desktop_pet.skydive_runtime.tool_bridge import _RUN_ALLOWED_TOOLS_CTX
        allowed = _RUN_ALLOWED_TOOLS_CTX.get() or getattr(cls, "_run_allowed_tools", None) or set(cls.PET_TOOL_WHITELIST)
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
        from modules.desktop_pet.skydive_runtime.tool_bridge import _RUN_ALLOWED_TOOLS_CTX
        allowed = _RUN_ALLOWED_TOOLS_CTX.get() or getattr(cls, "_run_allowed_tools", None) or set(cls.PET_TOOL_WHITELIST)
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
            except (OSError, ValueError, TypeError, KeyError) as _swallowed_err:
                logger.warning(f"[_parse_tool_call] 参数解析失败，按空参数处理: {_swallowed_err}")
            return {"tool": tool, "params": params, "text": raw}
        m = self._TOOL_BRACKET_RE.search(raw)
        if m:
            return {"tool": m.group(1).strip(), "params": {}, "text": raw}
        return None
