"""
工具注册中心 - 所有工具的集中注册表

支持：
1. 装饰器注册
2. 插件动态注册
3. 自动发现和加载
4. XML schema 生成 (Claude 风格工具定义)

两种行为，规则不同（模块级契约层见 modules.shared.plugin_api）：
* ``@ToolRegistry.register("add")`` 是**内置声明自己占的槽**。同名第二次声明
  是 bug，所以直接报错而不是静默覆盖——静默覆盖让两个都声称 ``add`` 的模块
  在下游无法分辨。
* :meth:`ToolRegistry.provide` 是**插件有意接管一个槽**，总是返回放回去的操作。
"""
from typing import Callable, Dict, Any, Optional, List, Union, Tuple
from dataclasses import dataclass, field
from datetime import datetime
import inspect
import threading
from utils.logger import setup_logger

logger = setup_logger("tool_registry")


class DuplicateToolError(ValueError):
    """同一个工具名被两处注册各自占用（插件互不知情）。

    ``name``/``owner`` 是给代码用的：报错文本给人看，而「现在谁在位」是上层
    （运行期自制插件的冲突报告）要说清楚的东西，不该靠解析字符串拿到。
    """

# @link:block FnInfraToolManagerToolRegistryInit_01fd33 = Structure
    def __init__(self, message: str, *, name: str = "", owner: str = "") -> None:
        super().__init__(message)
        self.name = name
        self.owner = owner


@dataclass
class ParamSchema:
    """参数定义 — 支持类型标注"""
    description: str = ""
    type: str = "string"  # string / number / boolean / array / object
    required: bool = False


@dataclass
class ToolInfo:
    """工具信息"""
    name: str
    func: Callable
    description: str = ""
    params: Dict[str, Union[str, ParamSchema]] = field(default_factory=dict)
    source: str = "builtin"  # builtin / plugin / dynamic / security
    plugin_name: str = ""
    registered_at: str = ""
    risk_level: str = "LOW"   # LOW / MEDIUM / HIGH / CRITICAL
    category: str = "query"   # query / mutation / admin — 用于角色权限过滤
    tags: List[str] = field(default_factory=list)  # 工具分组标签，如 ["file_rw", "git_dev"]
    priority: int = 0  # 优先级: 负数=低频（可简化描述），0=正常，正数=常用（详细描述）
    core: bool = False  # 核心工具：在模型 tools 数组中展示完整 schema；非核心仅按名称列出，需通过 query_tool_details 查询
    enabled: bool = True  # 是否启用（管理端可运行时开关，持久化到 data/tool_settings.json）

# @link:block FnInfraToolManagerToolRegistryPostInit_c0ad5e = Structure
    def __post_init__(self):
        if not self.registered_at:
            self.registered_at = datetime.now().isoformat()

# @link:block FnInfraToolManagerToolRegistryIsPluginTool_364de4 = Structure
    @property
    def is_plugin_tool(self) -> bool:
        """是否为插件工具（需要权限检查）"""
        return self.source == "plugin"

# @link:block FnInfraToolManagerToolRegistryIsSecurityTool_09afd0 = Structure
    @property
    def is_security_tool(self) -> bool:
        """是否为安全内置工具（不需要权限检查）"""
        return self.source == "security"

# @link:block FnInfraToolManagerToolRegistryIsBuiltinTool_f1875c = Structure
    @property
    def is_builtin_tool(self) -> bool:
        """是否为内置工具"""
        return self.source == "builtin"

# @link:block FnInfraToolManagerToolRegistryPermissions_38aba6 = Structure
    @property
    def permissions(self) -> List[str]:
        """从 category 推导所需权限"""
        perm_map = {
            "query": ["read"],
            "mutation": ["write"],
            "admin": ["admin"],
        }
        return perm_map.get(self.category, ["read"])

    # ------------------------------------------------------------------
    # XML Schema 生成 (Claude 风格工具定义)
    # ------------------------------------------------------------------

# @link:block FnInfraToolManagerToolRegistryParamDescription_26b92a = Structure
    def _param_description(self, name: str) -> str:
        """获取参数描述文本"""
        spec = self.params.get(name)
        if spec is None:
            return ""
        if isinstance(spec, ParamSchema):
            return spec.description
        return str(spec)

# @link:block FnInfraToolManagerToolRegistryParamType_76ff66 = Structure
    def _param_type(self, name: str) -> str:
        """获取参数类型"""
        spec = self.params.get(name)
        if isinstance(spec, ParamSchema):
            return spec.type
        return "string"

# @link:block FnInfraToolManagerToolRegistryRequiredParamsFromSignature_37dc41 = Structure
    def _required_params_from_signature(self) -> List[str]:
        """从函数签名推断必填参数，兼容旧的字符串 params 注册方式。"""
        required: List[str] = []
        try:
            sig = inspect.signature(self.func)
        except (TypeError, ValueError, AttributeError) as e:
            logger.warning(f"函数签名解析失败: {e}")
            return required
        for pname, param in sig.parameters.items():
            if pname.startswith("_") or pname == "kwargs":
                continue
            if param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue
            if param.default is inspect.Parameter.empty:
                required.append(pname)
        return required

    # Python 类型 → JSON Schema 类型映射
    _TYPE_MAP = {
        str: "string",
        int: "integer",
        float: "number",
        bool: "boolean",
        list: "array",
        dict: "object",
    }

# @link:block FnInfraToolManagerToolRegistryInferTypeFromSignature_596c72 = Structure
    def _infer_type_from_signature(self, pname: str) -> Optional[str]:
        """从函数签名的类型注解推断 JSON Schema 类型"""
        if not self.func:  # type: ignore[truthy-function]
            return None
        try:
            sig = inspect.signature(self.func)
            param = sig.parameters.get(pname)
            if not param or param.annotation is inspect.Parameter.empty:
                return None

            annotation = param.annotation
            # Optional[X] → 提取 X
            getattr(annotation, '__origin__', None)
            args = getattr(annotation, '__args__', ())
            if len(args) == 2 and type(None) in args:  # type: ignore[misc]
                annotation = args[0] if args[1] is type(None) else args[1]  # type: ignore[misc]

            return self._TYPE_MAP.get(annotation)
        except Exception as e:
            logger.debug(f"参数类型推断失败，回退 None: {e}")
            return None

# @link:block FnInfraToolManagerToolRegistryToJsonSchema_48cf0b = Structure
    def to_json_schema(self) -> dict:
        """生成 JSON Schema 描述 (用于 API tools 参数)

        类型推断优先级：ParamSchema.type > 函数签名注解 > 默认 string
        """
        properties = {}
        required = []
        for pname, pspec in self.params.items():
            ptype = self._param_type(pname)
            # 纯字符串 params 没有类型信息时，从函数签名推断
            if ptype == "string" and not isinstance(pspec, ParamSchema):
                inferred = self._infer_type_from_signature(pname)
                if inferred:
                    ptype = inferred
            schema_type = "string" if ptype in ("string", "text", "str") else ptype
            desc = self._param_description(pname)
            prop = {"type": schema_type}
            if desc:
                prop["description"] = desc
            properties[pname] = prop
            if isinstance(pspec, ParamSchema) and pspec.required:
                required.append(pname)

        for pname in self._required_params_from_signature():
            if pname in properties and pname not in required:
                required.append(pname)

        schema = {
            "type": "object",
            "properties": properties,
        }
        if required:
            schema["required"] = required
        return schema


class ToolRegistry:
    """
    工具注册中心（类级单例模式）

    统一管理所有可用工具，支持自动发现和动态注册。

    注意：_tools 和 _tools_lock 是**类变量**，所有实例共享同一份数据。
    这是有意设计——ToolRegistry 作为全局注册表，不需要多个实例。
    任何通过 @register 装饰器或 register() 方法注册的工具都会写入同一个 _tools 字典。
    """

    _tools: Dict[str, ToolInfo] = {}  # 类级单例：所有实例共享
    _tools_lock = threading.RLock()  # CONC-5: Protect concurrent access to _tools
    _logger = setup_logger("tool_registry")

    # 运行时启停持久化（data/tool_settings.json）
    # @link:block Tool_Enabled_Guard = Guard
    _disabled_tools: set = set()
    _disabled_loaded: bool = False
    _settings_lock = threading.RLock()

# @link:block FnInfraToolManagerToolRegistrySettingsPath_ff2bf2 = Structure
    @classmethod
    def _settings_path(cls):
        from pathlib import Path
        return Path(__file__).resolve().parents[2] / "data" / "tool_settings.json"

# @link:block FnInfraToolManagerToolRegistryLoadDisabled_28c563 = Structure
    @classmethod
    def _load_disabled(cls) -> None:
        if cls._disabled_loaded:
            return
        with cls._settings_lock:
            if cls._disabled_loaded:
                return
            try:
                import json
                path = cls._settings_path()
                if path.exists():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    cls._disabled_tools = set(data.get("disabled", []))
            except Exception as e:
                # 加载失败会把所有"已禁用"工具重新视为启用（权限/能力放宽），必须告警
                cls._logger.warning(f"工具禁用状态加载失败，禁用列表按空处理: {e}", exc_info=True)
            cls._disabled_loaded = True

# @link:block FnInfraToolManagerToolRegistrySetToolEnabled_bd0bcb = Structure
    @classmethod
    def set_tool_enabled(cls, name: str, enabled: bool) -> "Tuple[bool, str]":
        """运行时启用/禁用工具（持久化）。安全工具不可禁用。"""
        info = cls._tools.get(name)
        if info is None:
            return False, f"工具不存在: {name}"
        if info.source == "security":
            return False, "安全工具不可禁用"
        with cls._settings_lock:
            cls._load_disabled()
            if enabled:
                cls._disabled_tools.discard(name)
            else:
                cls._disabled_tools.add(name)
            info.enabled = enabled
            try:
                import json
                path = cls._settings_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps({"disabled": sorted(cls._disabled_tools)}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception as e:
                return False, f"持久化失败: {e}"
        return True, ""

# @link:block FnInfraToolManagerToolRegistryIsToolEnabled_de8108 = Structure
    @classmethod
    def is_tool_enabled(cls, name: str) -> bool:
        cls._load_disabled()
        return name not in cls._disabled_tools

# @link:block FnInfraToolManagerToolRegistryIsToolAvailable_c1e74b = Structure
    @classmethod
    def is_tool_available(cls, name: str) -> bool:
        """判断工具是否"可用"：已注册且未被禁用（含运行时开关与 enabled 标志）。

        用于可见性过滤——不可用工具不暴露给模型，防止误调用必然失败的工具。
        """
        info = cls.get_tool(name)
        if info is None:
            return False  # 未注册 → 不可用
        return info.enabled and cls.is_tool_enabled(name)


# @link:block FnInfraToolManagerToolRegistryRegister_251a15 = Structure
    @classmethod
    def register(
        cls,
        name: str = None,
        description: str = "",
        params: Dict[str, Any] = None,
        source: str = "builtin",
        plugin_name: str = "",
        risk_level: str = "LOW",
        category: str = "query",
        tags: List[str] = None,
        priority: int = 0,
        core: bool = False,
        replace: bool = False,
    ):
        """
        工具注册装饰器

        Example:
            @ToolRegistry.register("add", description="加法计算", tags=["math"])
            def add(a: int, b: int):
                return a + b

        同名已存在时报 DuplicateToolError：这是内置自己的槽，两处声明同一个名字
        是 bug 而不是配置，静默覆盖会让下游分辨不出谁赢了。插件换实现走
        :meth:`provide`；确实要覆盖内置（例如热替换测试）传 ``replace=True``。
        """
# @link:block FnInfraToolManagerToolRegistryDecorator_94d73d = Structure
        def decorator(func: Callable) -> Callable:
            tool_name = name or func.__name__

            # CONC-5: Protect tool registration with lock
            with cls._tools_lock:
                existing = cls._tools.get(tool_name)
                if existing is not None and not replace:
                    raise DuplicateToolError(
                        f"工具 {tool_name!r} 已由 "
                        f"{getattr(existing.func, '__qualname__', existing.func)!r} 注册，"
                        f"拒绝被 {getattr(func, '__qualname__', func)!r} 覆盖"
                        "（插件接管请用 ToolRegistry.provide，明确覆盖传 replace=True）"
                    )
                cls._tools[tool_name] = ToolInfo(
                    name=tool_name,
                    func=func,
                    description=description or func.__doc__ or "",
                    params=params or {},
                    source=source,
                    plugin_name=plugin_name,
                    risk_level=risk_level,
                    category=category,
                    tags=tags or [],
                    priority=priority,
                    core=core,
                )

                cls._logger.debug(f"注册工具: {tool_name} (来源: {source}, 风险: {risk_level}, 类别: {category}, 标签: {tags or []}, 优先级: {priority})")
            return func

        return decorator

# @link:block FnInfraToolManagerToolRegistryRegisterTool_c17335 = Structure
    @classmethod
    def register_tool(
        cls,
        name: str,
        func: Callable,
        description: str = "",
        params: Dict[str, Any] = None,
        source: str = "dynamic",
        plugin_name: str = "",
        risk_level: str = "LOW",
        category: str = "query",
        tags: List[str] = None,
        priority: int = 0,
        core: bool = False,
    ) -> bool:
        """
        直接注册工具（用于插件动态注册）

        Example:
            ToolRegistry.register_tool(
                name="my_tool",
                func=my_function,
                description="我的工具",
                source="plugin",
                plugin_name="my_plugin",
                tags=["file_rw"]
            )
        """
        # CONC-5: Protect with lock
        with cls._tools_lock:
            if name in cls._tools:
                cls._logger.warning(f"工具 {name} 已存在，将被覆盖")

            cls._tools[name] = ToolInfo(
                name=name,
                func=func,
                description=description or func.__doc__ or "",
                params=params or {},
                source=source,
                plugin_name=plugin_name,
                risk_level=risk_level,
                category=category,
                tags=tags or [],
                priority=priority,
                core=core,
            )

            cls._logger.debug(f"注册工具: {name} (来源: {source}, 插件: {plugin_name}, 标签: {tags or []}, 优先级: {priority})")
        return True

# @link:block FnInfraToolManagerToolRegistryProvide_d6b966 = Structure
    @classmethod
    def provide(
        cls,
        name: str,
        func: Callable,
        description: str = "",
        params: Dict[str, Any] = None,
        plugin_name: str = "",
        risk_level: str = "LOW",
        category: str = "query",
        tags: List[str] = None,
        priority: int = 0,
        core: bool = False,
        replace: bool = False,
    ):
        """占一个工具槽，返回把自己放回去的操作。

        与 ``register_tool`` 的区别就是「接管」和「添加」的区别：这里盖掉的是什
        么原实现不需要调用方记住，撤销操作自带。遮蔽内置工具是**有意的**（这就
        是换实现的机制）；盖掉另一个插件占用的同名工具则报
        :class:`DuplicateToolError`——两个互不知情的提交抢同一个工具名是 bug。
        ``replace=True`` 是那句「明确覆盖传 replace=True」：调用方知道自己是在按
        持久化的顺序重新接管（重启恢复就是这种情况），拒绝就不再是它要的保护。

        撤销按身份判断：如果这个名字后来又被别的挂载改写，本次撤销什么都不做，
        而不是把别人的实现换成自己的（半撤销比不撤销更糟）。
        """
        with cls._tools_lock:
            previous = cls._tools.get(name)
            if (
                previous is not None
                and not replace
                and previous.source == "plugin"
                and previous.plugin_name
                and previous.plugin_name != plugin_name
            ):
                raise DuplicateToolError(
                    f"工具 {name!r} 已被插件 {previous.plugin_name!r} 占用，"
                    f"插件 {plugin_name!r} 不能盖在它上面（先卸前者，或换名字）",
                    name=name,
                    owner=previous.plugin_name,
                )
            info = ToolInfo(
                name=name,
                func=func,
                description=description or func.__doc__ or "",
                params=params or {},
                source="plugin",
                plugin_name=plugin_name,
                risk_level=risk_level,
                category=category,
                tags=tags or [],
                priority=priority,
                core=core,
            )
            cls._tools[name] = info

        cls._logger.info(
            f"接管工具: {name}"
            + (f"（原实现来源 {previous.source}）" if previous is not None else "（新槽）")
            + (f" 插件={plugin_name}" if plugin_name else "")
        )

# @link:block FnInfraToolManagerToolRegistryUndo_6faeb9 = Structure
        def undo() -> None:
            with cls._tools_lock:
                if cls._tools.get(name) is not info:
                    return
                if previous is None:
                    del cls._tools[name]
                else:
                    cls._tools[name] = previous

        return undo

# @link:block FnInfraToolManagerToolRegistryUnregister_294d33 = Structure
    @classmethod
    def unregister(cls, name: str) -> bool:
        """注销工具"""
        # CONC-5: Protect with lock
        with cls._tools_lock:
            if name in cls._tools:
                tool = cls._tools[name]
                del cls._tools[name]
                cls._logger.info(f"注销工具: {name} (来源: {tool.source})")
                return True
        return False
    
# @link:block FnInfraToolManagerToolRegistryGetTool_b165cf = Structure
    @classmethod
    def get_tool(cls, name: str) -> Optional[ToolInfo]:
        """获取工具"""
        return cls._tools.get(name)
    
# @link:block FnInfraToolManagerToolRegistryGetFunc_b3ae6c = Structure
    @classmethod
    def get_func(cls, name: str) -> Optional[Callable]:
        """获取工具函数"""
        tool = cls._tools.get(name)
        return tool.func if tool else None

    # ── 批量查询方法（供安全门控、权限过滤等使用） ──

# @link:block FnInfraToolManagerToolRegistryGetToolsByRisk_c62293 = Structure
    @classmethod
    def get_tools_by_risk(cls, level: str) -> set:
        """返回指定风险等级的工具名集合（如 'HIGH'、'CRITICAL'）"""
        with cls._tools_lock:
            return {name for name, info in cls._tools.items() if info.risk_level == level}

# @link:block FnInfraToolManagerToolRegistryGetMutationTools_32e7f8 = Structure
    @classmethod
    def get_mutation_tools(cls) -> set:
        """返回所有有副作用的写/执行/控制工具（mutation / admin / execute，以及 MEDIUM+ 的 browser / control）。"""
        with cls._tools_lock:
            return {
                name
                for name, info in cls._tools.items()
                if info.category in ("mutation", "admin", "execute")
                or (
                    info.category in ("browser", "control")
                    and str(info.risk_level or "").upper() in ("MEDIUM", "HIGH", "CRITICAL")
                )
            }

# @link:block FnInfraToolManagerToolRegistryGetToolsByTag_90f623 = Structure
    @classmethod
    def get_tools_by_tag(cls, tag: str) -> set:
        """返回包含指定 tag 的工具名集合"""
        with cls._tools_lock:
            return {name for name, info in cls._tools.items() if tag in info.tags}

# @link:block FnInfraToolManagerToolRegistryListTools_e33105 = Structure
    @classmethod
    def list_tools(cls, source: str = None) -> Dict[str, Dict[str, Any]]:
        """列出所有已注册工具"""
        result = {}

        # CONC-5: Protect read to avoid concurrent modification issues
        with cls._tools_lock:
            for name, tool in cls._tools.items():
                if source and tool.source != source:
                    continue

                result[name] = {
                    "description": tool.description,
                    "params": tool.params,
                    "source": tool.source,
                    "plugin_name": tool.plugin_name,
                    "risk_level": tool.risk_level,
                    "category": tool.category,
                    "tags": list(tool.tags),
                    "registered_at": tool.registered_at,
                    "enabled": tool.enabled and cls.is_tool_enabled(name),
                    "core": tool.core,
                }

        return result
    
# @link:block FnInfraToolManagerToolRegistryListBySource_b3b046 = Structure
    @classmethod
    def list_by_source(cls) -> Dict[str, List[str]]:
        """按来源分组列出工具"""
        result: Dict[str, List[str]] = {
            "builtin": [],
            "plugin": [],
            "dynamic": []
        }
        
        for name, tool in cls._tools.items():
            if tool.source in result:
                result[tool.source].append(name)
        
        return result
    
# @link:block FnInfraToolManagerToolRegistryGetPlugins_244247 = Structure
    @classmethod
    def get_plugins(cls) -> List[str]:
        """获取已注册工具的插件列表"""
        plugins = set()
        for tool in cls._tools.values():
            if tool.plugin_name:
                plugins.add(tool.plugin_name)
        return list(plugins)
    
# @link:block FnInfraToolManagerToolRegistryGetFilteredTools_2fb0cc = Structure
    @classmethod
    def _get_filtered_tools(cls, tool_whitelist: List[str] = None) -> List[ToolInfo]:
        """按白名单过滤工具，支持 tag: 前缀

        Examples:
            ["read_file", "tag:git_dev"] → read_file + 所有 git_dev 标签的工具
        """
        if tool_whitelist is None or "*" in (tool_whitelist or []):
            cls._load_disabled()
            return [
                t for t in cls._tools.values()
                if t.source == "security" or (t.enabled and t.name not in cls._disabled_tools)
            ]

        result = []
        tag_filters = set()
        name_filters = set()

        for item in tool_whitelist:
            if item.startswith("tag:"):
                tag = item[4:]  # 移除 "tag:" 前缀
                tag_filters.add(tag)
            else:
                name_filters.add(item)

        # 添加名字匹配的工具
        for name, info in cls._tools.items():
            if name in name_filters:
                result.append(info)
            elif tag_filters:
                # 检查工具标签是否匹配任何 tag_filters
                if any(tag in info.tags for tag in tag_filters):
                    result.append(info)

        # 运行时禁用（管理端启停）过滤——安全工具除外
        cls._load_disabled()
        result = [
            t for t in result
            if t.source == "security" or (t.enabled and t.name not in cls._disabled_tools)
        ]
        return result

# @link:block FnInfraToolManagerToolRegistryGetToolsForApi_91b1ca = Structure
    @classmethod
    def get_tools_for_api(cls, tool_whitelist: List[str] = None, sort_by_priority: bool = True) -> List[Dict]:
        """将所有已注册工具转换为 API tools 参数格式

        用于 Qwen/OpenAI 兼容的原生工具调用 API。

        Args:
            tool_whitelist: 工具白名单，None 或 ["*"] 表示全部
            sort_by_priority: 是否按优先级排序（常用工具靠前，缓存友好）

        Returns:
            API 工具列表：[{"type": "function", "function": {...}}, ...]
        """
        filtered = cls._get_filtered_tools(tool_whitelist)

        # 按优先级排序: 高优先级工具靠前（负数 → 0 → 正数）
        # 这样让常用工具的描述在 API schema 开头，缓存更友好
        if sort_by_priority:
            filtered = sorted(filtered, key=lambda t: (-t.priority, t.name))

        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.to_json_schema(),
                },
            }
            for t in filtered
        ]

    # 小规模角色专属白名单阈值：显式点名且总数不超过此值时，直接返回完整 schema；
    # 超过此值（如 large 展开 * 后的全量可见列表）严格按 core=True 分层缩减。
    _SMALL_WHITELIST_SCHEMA_LIMIT: int = 18

# @link:block FnInfraToolManagerToolRegistryGetCoreToolsForApi_1c6825 = Structure
    @classmethod
    def get_core_tools_for_api(cls, tool_whitelist: List[str] = None, sort_by_priority: bool = True) -> List[Dict]:
        """仅返回核心工具的完整 schema（core=True 或小规模角色专属白名单中的工具）。

        非核心工具不返回 schema，模型需通过 query_tool_details 查询后才能调用。
        小规模专属白名单（非 * 通配且总数 <= _SMALL_WHITELIST_SCHEMA_LIMIT）或完全不含 core 工具时，
        即使是非核心也返回完整 schema，避免仅配置了少量非核心工具的角色拿到空列表而无法调用。

        Returns:
            API 工具列表：[{"type": "function", "function": {...}}, ...]
        """
        filtered = cls._get_filtered_tools(tool_whitelist)
        is_wildcard = tool_whitelist is None or "*" in tool_whitelist
        promote_all = (
            not is_wildcard
            and 0 < len(filtered) <= cls._SMALL_WHITELIST_SCHEMA_LIMIT
        ) or (bool(filtered) and not any(t.core for t in filtered))

        if sort_by_priority:
            filtered = sorted(filtered, key=lambda t: (-t.priority, t.name))

        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.to_json_schema(),
                },
            }
            for t in filtered
            if t.core or promote_all
        ]

# @link:block FnInfraToolManagerToolRegistryListNonCoreTools_dc42e3 = Structure
    @classmethod
    def list_non_core_tools(cls, tool_whitelist: List[str] = None) -> List[Dict[str, str]]:
        """列出未随 API 附带完整 schema 的非核心工具名称和简短描述（用于 prompt 展示）。

        与 get_core_tools_for_api 严格互补，保证已下发 schema 的工具不会在提示词中被重复标为“未附带参数定义”。

        Returns:
            [{"name": "tool_name", "description": "简短描述"}, ...]
        """
        filtered = cls._get_filtered_tools(tool_whitelist)
        is_wildcard = tool_whitelist is None or "*" in tool_whitelist
        promote_all = (
            not is_wildcard
            and 0 < len(filtered) <= cls._SMALL_WHITELIST_SCHEMA_LIMIT
        ) or (bool(filtered) and not any(t.core for t in filtered))
        if promote_all:
            return []
        return [
            {"name": t.name, "description": t.description}
            for t in filtered
            if not t.core
        ]

# @link:block FnInfraToolManagerToolRegistryClearDynamic_7152ec = Structure
    @classmethod
    def clear_dynamic(cls) -> int:
        """清空动态注册的工具（保留内置）"""
        count = 0
        to_remove = []
        
        for name, tool in cls._tools.items():
            if tool.source == "dynamic":
                to_remove.append(name)
        
        for name in to_remove:
            del cls._tools[name]
            count += 1
        
        cls._logger.info(f"清空 {count} 个动态工具")
        return count


# @link:block FnInfraToolManagerToolRegistryRegisterTool_2e1f14 = Structure
def register_tool(
    name: str,
    func: Callable,
    description: str = "",
    params: Dict[str, str] = None,
    plugin_name: str = ""
):
    """快捷函数：注册工具"""
    return ToolRegistry.register_tool(
        name=name,
        func=func,
        description=description,
        params=params,
        source="plugin" if plugin_name else "dynamic",
        plugin_name=plugin_name
    )
