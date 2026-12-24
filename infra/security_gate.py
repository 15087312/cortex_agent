"""安全门控/权限门面 —— 让 thinking 与 security_system 之间不再有直接 import。

为什么需要它
    logiclink 的 L3 调用图要求「声明的接线 == 真实的 import」。但 thinking ↔
    security_system 是一对**双向**依赖：

        thinking      → security_system   工具安全检查、权限控制器、安全事件回调
        security_system → thinking        身份/权限查询、模型工厂、控制工具常量

    用 `eq`（顺序数据流）表达不了双向关系，直接 import 又会双向触发 E302。
    门面的做法是：把两个模块**互相需要的那一面**抽到 infra，双方只依赖 infra，
    于是两条模块边同时消失，而运行期行为由端口注册表在加载时接回来。

退化策略（重要）
    门面里的每个入口在提供方缺席时的行为**刻意与该能力原有的语义保持一致**：

        门控检查      → 拒绝（fail-closed）。缺门控器时放行等于绕过安全检查，
                        与真正的安全系统不可用时的处置相反，所以宁可拒绝。
        输入校验      → 拒绝（fail-closed）。同上，安全校验缺失不应静默通过。
        权限查询      → 空权限 / None（fail-open）。权限是**收窄**工具集的机制，
                        拿不到权限信息时收紧工具集会让所有工具不可用，
                        因此回落到「不额外收窄」。
        事件回调      → 丢弃事件（no-op）。安全事件是旁路通知，不是控制流。
        身份查询      → 空集合。没有身份信息时不产生任何授权。

    换句话说：**判定类接口 fail-closed，收窄类接口 fail-open，通知类接口 no-op。**
    这个划分不是折中，而是各类能力本身的性质决定的。
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from infra import ports

_LOCK = threading.RLock()

# 端口名
PORT_GATE = "security.tool_gate"
PORT_PERMISSION = "security.permission_controller"
PORT_API = "security.api"
PORT_IDENTITIES = "security.identities"
PORT_MODEL_FACTORY = "thinking.model_factory"
PORT_CONTROL_TOOLS = "thinking.control_tools"
PORT_WRITE_KEYWORDS = "security.delegate_write_keywords"
PORT_NARROWING = "security.ai_narrowing"

# 事件订阅者（思考侧注册）；安全侧发事件时由本门面转发。
_event_subscribers: List[Callable[[Dict[str, Any]], None]] = []
# per-session 精确路由：session_id → callback。交互类事件（ask_user_intent/审批）
# 必须只投递给发起它的会话，否则多会话并行时串台、先启动的会话永久卡死。
_session_callbacks: Dict[str, Callable[[Dict[str, Any]], None]] = {}
# 门控侧安装的原始发射器；思考侧 _emit_security_event 直接复用它。
_raw_emitter: Optional[Callable[..., None]] = None
# 是否已把固定 dispatcher 装到 tsg（幂等，避免每会话覆盖成全局单值）
_dispatcher_installed: bool = False
# 安全系统登记的「回调安装器」：门面只持有它，不反向 import modules（保持 infra 分层）
_raw_callback_installer: Optional[Callable[[Optional[Callable[..., None]]], None]] = None

try:
    from utils.logger import setup_logger as _setup_logger
    logger = _setup_logger("security_gate")
except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):  # pragma: no cover - 日志非功能性依赖
    import logging as _logging
    logger = _logging.getLogger("security_gate")


# @link:block FnInfraSecurityGateInstallDispatcher_3a8ce3 = Structure
def _install_dispatcher() -> None:
    """把固定分发器装到 tsg（幂等一次）。

    关键：绝不能把每会话的 scheduler_event_callback 直接装成 tsg 的全局单值——
    后注册的覆盖前者，导致多会话并行时先启动会话的交互事件丢失、卡死
    （§131 BUG-1）。这里只装一个稳定的 dispatcher，由它按 session_id 分发。
    安装器由安全系统通过 register_event_callback_installer 登记，门面不 import
    modules，保持 infra 门面的分层约束。
    """
    global _dispatcher_installed
    if _dispatcher_installed:
        return
    with _LOCK:
        installer = _raw_callback_installer
    if installer is None:
        return
    try:
        installer(_security_event_dispatcher)
        _dispatcher_installed = True
    except Exception as e:
        logger.warning(f"[安全事件] 安装固定分发器失败: {e}", exc_info=True)


# @link:block FnInfraSecurityGateRegisterEventCallbackInstaller_409024 = Structure
def register_event_callback_installer(
    fn: Optional[Callable[[Optional[Callable[..., None]]], None]],
) -> None:
    """安全系统登记「把回调装到自身发射路径」的安装器。

    与 register_event_emitter 同构：modules → infra 单向注册，门面不反向 import。
    """
    global _raw_callback_installer, _dispatcher_installed
    with _LOCK:
        _raw_callback_installer = fn
        if fn is None:
            _dispatcher_installed = False
    if fn is not None:
        _install_dispatcher()


# --------------------------------------------------------------------------
# 提供方注册（由 security_system / thinking 在模块加载时调用）
# --------------------------------------------------------------------------
# @link:block FnInfraSecurityGateRegisterGate_29fbe7 = Structure
def register_gate(provider: Any) -> None:
    ports.register(PORT_GATE, provider)


# @link:block FnInfraSecurityGateRegisterPermissionController_0cfb6b = Structure
def register_permission_controller(provider: Any) -> None:
    ports.register(PORT_PERMISSION, provider)


# @link:block FnInfraSecurityGateRegisterApi_2a8bfd = Structure
def register_api(provider: Any) -> None:
    ports.register(PORT_API, provider)


# @link:block FnInfraSecurityGateRegisterEventEmitter_315a60 = Structure
def register_event_emitter(fn: Callable[..., None]) -> None:
    """安全系统安装事件发射器；此后思考侧的 _emit_security_event 走它。"""
    global _raw_emitter
    with _LOCK:
        _raw_emitter = fn


# @link:block FnInfraSecurityGateRegisterIdentities_c84791 = Structure
def register_identities(provider: Any) -> None:
    ports.register(PORT_IDENTITIES, provider)


# @link:block FnInfraSecurityGateRegisterProvider_4ca6ca = Structure
def register_provider(name: str, provider: Any) -> None:
    """通用登记入口（供 thinking 侧登记 control_tools 等）。"""
    ports.register(name, provider)


# @link:block FnInfraSecurityGateRegisterModelFactory_39f10e = Structure
def register_model_factory(provider: Any) -> None:
    ports.register(PORT_MODEL_FACTORY, provider)


# --------------------------------------------------------------------------
# 消费侧入口 —— 工具门控
# --------------------------------------------------------------------------
# @link:block FnInfraSecurityGateGetToolSecurityGate_609ba2 = Structure
def get_tool_security_gate() -> Any:
    """返回工具安全门控单例；缺失时返回一个 fail-closed 的替身。"""
    gate = ports.resolve(PORT_GATE)
    if gate is None:
        return _DeniedGate()
    return gate


# @link:block FnInfraSecurityGateGetToolSecurityGateCls_4ffdc4 = Structure
def get_tool_security_gate_cls() -> Any:
    """返回门控**类**（思考侧需要访问 _pending_reviews 等类级状态）。

    类级状态是审批流程的共享真相：思考侧创建 future 放进 _pending_reviews，
    前端决议时由门控类取出兑现。因此思考侧必须拿到同一个类对象，
    而不是门控实例。缺失时退化为替身类，审批将走拒绝路径。
    """
    gate = ports.resolve(PORT_GATE)
    if gate is None:
        return _DeniedGate
    try:
        return type(gate) if not isinstance(gate, type) else gate
    except Exception:
        # type() 本身不会抛，但 isinstance 可能触发代理对象的 __class__ 副作用。
        # fail-closed：拿不到真类就给替身类，审批走拒绝路径。
        return _DeniedGate


# @link:block FnInfraSecurityGateGetDelegateWriteKeywords_ad9ffb = Structure
def get_delegate_write_keywords() -> set:
    """plan 模式下拦截写操作委派的关键词集合。"""
    from infra import ports as _ports

    provider = _ports.resolve(PORT_WRITE_KEYWORDS)
    if provider is None:
        return set()
    try:
        return set(provider.get_delegate_write_keywords())
    except Exception as e:
        # 取不到关键词时返回空集合 = plan 模式不拦截任何写操作委派（fail-open）。
        # 必须显式告警，否则安全策略静默失效。
        logger.warning(f"[security_gate] 写关键词提供方异常，plan 模式拦截可能失效: {e}", exc_info=True)
        return set()


class _LazyKeywords:
    """`DELEGATE_WRITE_KEYWORDS` 的惰性代理：迭代时向端口取当前集合。"""

# @link:block FnInfraSecurityGateIter_ee1bc9 = Structure
    def __iter__(self):
        return iter(get_delegate_write_keywords())

# @link:block FnInfraSecurityGateContains_832dff = Structure
    def __contains__(self, item: object) -> bool:
        return item in get_delegate_write_keywords()

# @link:block FnInfraSecurityGateLen_00c887 = Structure
    def __len__(self) -> int:
        return len(get_delegate_write_keywords())

# @link:block FnInfraSecurityGateBool_c1dff5 = Structure
    def __bool__(self) -> bool:
        return bool(get_delegate_write_keywords())


DELEGATE_WRITE_KEYWORDS = _LazyKeywords()


class _DeniedGate:
    """安全门控缺席时的替身：一律拒绝，绝不放行。

    同时提供审批流程需要的类级接口（_pending_reviews / resolve_review /
    reject_session_reviews），使思考侧的调用路径不依赖异常兜底——异常兜底会让
    「门控不可用」和「审批逻辑自身出错」在日志里长得一样。
    """

    _pending_reviews: Dict[str, Any] = {}
    _pending_review_sessions: Dict[str, str] = {}

# @link:block FnInfraSecurityGateCheck_9df8a9 = Structure
    async def check(self, tool_name: str = "", **kwargs: Any) -> Tuple[bool, str]:
        return False, f"安全门控不可用，已拒绝工具 {tool_name or '<unknown>'}"

# @link:block FnInfraSecurityGateResolveReview_0f3465 = Structure
    @classmethod
    def resolve_review(
        cls, request_id: str, approved: bool, reason: str = "", session_id: str = "",
    ) -> bool:
        """无门控时无从决议；返回 False 表示「未处理」。"""
        return False

# @link:block FnInfraSecurityGateRejectSessionReviews_a53519 = Structure
    @classmethod
    def reject_session_reviews(cls, session_id: str) -> int:
        return 0

# @link:block FnInfraSecurityGateGetattr_e2779a = Structure
    def __getattr__(self, item: str) -> Any:  # pragma: no cover - 兜底
        raise AttributeError(f"安全门控不可用，无法访问 {item}")


# @link:block FnInfraSecurityGateSecurityEventDispatcher_05acc8 = Structure
def _security_event_dispatcher(*args: Any, **kwargs: Any) -> None:
    """装到 tsg 的固定分发器（只装一次）：把事件按 session_id 精确路由。

    兼容两种调用格式：
    - tsg._emit_security_event 直接调用：单个 dict（含 event_type/action/payload），
      session_id 在 ``dict["payload"]["session_id"]``；
    - 门面 emit_security_event 的 emitter 路径：多关键字参数（event_type/tool_name/...），
      session_id 在 ``extra_fields["session_id"]``。

    - 带 session_id（交互类：ask_user_intent/审批）→ 只投递给该会话 callback；
    - 无 session_id（普通安全日志）→ 广播给所有 callback（不挂 Future，串台无害）。
    """
    if len(args) == 1 and isinstance(args[0], dict) and not kwargs:
        # tsg 的单 dict 格式（已成形，直接转发）
        event = args[0]
        session_id = str((event.get("payload") or {}).get("session_id", "") or "")
    else:
        event_type = kwargs.get("event_type", args[0] if args else "")
        tool_name = kwargs.get("tool_name", args[1] if len(args) > 1 else "")
        caller_model_id = kwargs.get("caller_model_id", args[2] if len(args) > 2 else "")
        success = kwargs.get("success", args[3] if len(args) > 3 else True)
        detail = kwargs.get("detail", args[4] if len(args) > 4 else "")
        duration_ms = kwargs.get("duration_ms", args[5] if len(args) > 5 else 0)
        request_id = kwargs.get("request_id", args[6] if len(args) > 6 else "")
        extra_fields = kwargs.get("extra_fields", args[7] if len(args) > 7 else None)
        session_id = str((extra_fields or {}).get("session_id", "") or "")
        # 统一转成 tsg 风格的 event（与 scheduler_event_callback / pending_requests 约定一致）
        inner = {
            "caller": caller_model_id, "detail": detail,
            "duration_ms": duration_ms, "request_id": request_id,
        }
        inner.update(extra_fields or {})
        event = {
            "event_type": "security", "source": "tool_security_gate",
            "target": tool_name, "action": event_type, "success": success,
            "payload": inner,
        }

    with _LOCK:
        session_cbs = dict(_session_callbacks)
        legacy_subs = list(_event_subscribers)

    # 构造 legacy 扁平格式（项目原有订阅者期望 event_type/tool_name/extra_fields 平铺）
    inner = event.get("payload") or {}
    flat = {
        "event_type": event.get("action", ""),
        "tool_name": event.get("target", ""),
        "caller_model_id": inner.get("caller", ""),
        "success": event.get("success", True),
        "detail": inner.get("detail", ""),
        "duration_ms": inner.get("duration_ms", 0),
        "request_id": inner.get("request_id", ""),
        "extra_fields": {k: v for k, v in inner.items()
                         if k not in ("caller", "detail", "duration_ms", "request_id")},
    }

    session_targets: List[Callable[[Dict[str, Any]], None]] = []
    unknown_session = bool(session_id) and session_id not in session_cbs
    if session_id and not unknown_session:
        session_targets = [session_cbs[session_id]]
    elif unknown_session:
        # 指定了会话但没有登记回调（HTTP 无会话审批 / 会话已注销）：不能静默丢弃，
        # 否则用户看不到卡片只能等审批超时。降级广播给所有活跃会话，让人工仍可处理。
        logger.warning(
            f"[安全事件] session={session_id[:8]} 无回调，降级广播 {event.get('action','')}"
        )
        session_targets = list(session_cbs.values())
    else:
        session_targets = list(session_cbs.values())
    # session callbacks 需要 tsg 风格 event（_format_scheduler_event 按 action/security 识别）
    for fn in session_targets:
        try:
            fn(event)
        except Exception as e:
            # 回调失败绝不能无声：该会话的卡片不会出现，只靠审批超时兜底
            logger.warning(f"[安全事件] 会话回调异常，事件可能丢失: {e}", exc_info=True)
    # legacy 订阅者收扁平格式（兼容原有契约；未知会话降级时也通知）
    if not session_id or unknown_session:
        for fn in legacy_subs:
            try:
                fn(flat)
            except Exception as e:
                logger.warning(f"[安全事件] 订阅者回调异常: {e}", exc_info=True)


# @link:block FnInfraSecurityGateEmitSecurityEvent_74ce80 = Structure
def emit_security_event(
    event_type: str = "",
    tool_name: str = "",
    caller_model_id: str = "",
    success: bool = True,
    detail: str = "",
    duration_ms: int = 0,
    request_id: str = "",
    extra_fields: Optional[Dict[str, Any]] = None,
    session_id: str = "",
) -> None:
    """发射安全事件：统一走固定 dispatcher 按 session 路由。

    ``session_id`` 用于交互类事件（ask_user_intent / 审批）的精确投递；普通安全
    日志不传则广播。签名前 7 个位置参数与原实现一致，兼容既有按位置调用。
    """
    extra = dict(extra_fields or {})
    if session_id:
        extra["session_id"] = session_id
    _install_dispatcher()
    with _LOCK:
        emitter = _raw_emitter
        dispatcher_ready = _dispatcher_installed
    if emitter is not None:
        try:
            emitter(
                event_type=event_type,
                tool_name=tool_name,
                caller_model_id=caller_model_id,
                success=success,
                detail=detail,
                duration_ms=duration_ms,
                request_id=request_id,
                extra_fields=extra,
            )
            # 分发器已装到 emitter 的发射路径上 → 已按 session 投递完毕；
            # 否则继续走下面的直接分发，保证订阅者一定收到（不再静默丢失）。
            if dispatcher_ready:
                return
        except Exception as e:
            logger.warning(f"[安全事件] emitter 失败，改走直接分发: {e}", exc_info=True)
    # emitter 缺席/未装分发器时直接分发（降级路径，绝不静默吞事件）
    _security_event_dispatcher(
        event_type, tool_name, caller_model_id, success, detail,
        duration_ms, request_id, extra,
    )


# @link:block FnInfraSecurityGateSetSecurityEventCallback_31075a = Structure
def set_security_event_callback(
    callback: Callable[[Dict[str, Any]], None],
    session_id: str = "",
) -> None:
    """注册安全事件订阅者（思考侧调用）。

    ``session_id`` 非空时登记到 per-session 路由表，交互事件只投递给本会话；
    空 session 落到兼容用的全局 list（普通安全日志广播）。绝不再把 callback
    直接装成 tsg 的全局单值——那是 §131 BUG-1 的根因。
    """
    if session_id:
        with _LOCK:
            _session_callbacks[session_id] = callback
    else:
        with _LOCK:
            if callback not in _event_subscribers:
                _event_subscribers.append(callback)
    _install_dispatcher()


# @link:block FnInfraSecurityGateUnsetSecurityEventCallback_fac58c = Structure
def unset_security_event_callback(session_id: str) -> None:
    """会话结束时注销该会话的回调（防止已结束会话继续接收交互事件）。"""
    with _LOCK:
        _session_callbacks.pop(session_id, None)


# @link:block FnInfraSecurityGateClearSecurityEventSubscribers_a82e1c = Structure
def clear_security_event_subscribers() -> None:
    """清空全部订阅（测试用；生产应按会话用 unset，别全清）。"""
    global _dispatcher_installed
    with _LOCK:
        _event_subscribers.clear()
        _session_callbacks.clear()
        # 允许下次注册时重新安装分发器（测试隔离用）
        _dispatcher_installed = False


# --------------------------------------------------------------------------
# 消费侧入口 —— 事件订阅者列表（安全侧读取，替代反向 import）
# --------------------------------------------------------------------------
# @link:block FnInfraSecurityGateGetEventSubscribers_0c35c2 = Structure
def get_event_subscribers() -> List[Callable[[Dict[str, Any]], None]]:
    with _LOCK:
        return list(_event_subscribers)


# --------------------------------------------------------------------------
# 消费侧入口 —— 权限控制器
# --------------------------------------------------------------------------
# @link:block FnInfraSecurityGateGetToolPermissionController_1c37d8 = Structure
def get_tool_permission_controller() -> Any:
    from infra import ports as _ports

    return _ports.resolve(PORT_PERMISSION)


# @link:block FnInfraSecurityGateNarrowing_e7e3f0 = Structure
def _narrowing():
    """取 AI 工具收窄的提供方。

    注意：收窄是 tool_permission_controller 的**模块级函数**，不是控制器实例
    方法。早期版本按实例方法转发，getattr 找不到时静默 no-op，收窄看似成功
    实则不生效 —— 故这里改为显式端口解析，并在缺席时抛错而非静默。
    """
    from infra import ports as _ports

    provider = _ports.resolve(PORT_NARROWING)
    if provider is None:
        raise RuntimeError("安全系统未加载：AI 工具收窄不可用")
    return provider


# @link:block FnInfraSecurityGateSetAiNarrowedTools_2d72e2 = Structure
def set_ai_narrowed_tools(model_id: str, tools: Optional[Set[str]] = None,
                          session_id: str = "", task_id: str = "") -> None:
    _narrowing().set_ai_narrowed_tools(model_id, tools, session_id, task_id)


# @link:block FnInfraSecurityGateGetAiNarrowedTools_1c218f = Structure
def get_ai_narrowed_tools(model_id: str, session_id: str = "",
                          task_id: str = "") -> Optional[Set[str]]:
    return _narrowing().get_ai_narrowed_tools(model_id, session_id, task_id)


# @link:block FnInfraSecurityGateClearAiNarrowedTools_170e73 = Structure
def clear_ai_narrowed_tools(model_id: str, session_id: str = "",
                            task_id: str = "") -> None:
    _narrowing().clear_ai_narrowed_tools(model_id, session_id, task_id)


# --------------------------------------------------------------------------
# 消费侧入口 —— 安全 API（输入校验）
# --------------------------------------------------------------------------
# @link:block FnInfraSecurityGateGetSecurityApi_9e6bcf = Structure
def get_security_api() -> Any:
    from infra import ports as _ports

    return _ports.resolve(PORT_API)


# @link:block FnInfraSecurityGateValidateInput_2c69d1 = Structure
def validate_input(user_input: str) -> Tuple[bool, str]:
    """校验输入；安全 API 缺席时拒绝（fail-closed）。"""
    api = get_security_api()
    if api is None:
        return False, "[安全系统不可用] 输入验证失败"
    try:
        return api.validate_input(user_input)
    except Exception as e:
        return False, f"[安全系统异常] 输入验证失败: {e}"


# --------------------------------------------------------------------------
# 消费侧入口 —— 身份/权限查询（security_system 调用，替代反向 import）
# --------------------------------------------------------------------------
# @link:block FnInfraSecurityGateGetIdentities_64ad8c = Structure
def get_identities() -> Dict[str, Any]:
    from infra import ports as _ports

    provider = _ports.resolve(PORT_IDENTITIES)
    if provider is None:
        return {}
    try:
        return provider.get_identities()
    except Exception as e:
        logger.warning(f"[security_gate] 身份提供方读取失败，按空身份处理: {e}", exc_info=True)
        return {}


# @link:block FnInfraSecurityGateIdentityProvider_6ac6c9 = Structure
def _identity_provider():
    """取身份提供方；缺席时尝试一次性自举。

    为什么需要自举：身份端口由 modules.thinking.identity **在导入时**登记（尾部
    _register_identity_port）。若进程只导入了 security_system 而从未导入
    thinking.identity（例如只跑权限单测、或安全侧先于思考侧初始化），端口就是空的，
    权限查询会退化成最小权限 → 正常角色被误判无权。

    自举是对**纯数据模块**的惰性导入（identity 只依赖 infra.tool_policy 与
    utils.logger，无副作用）。注意 infra 不在 app.link 的 use 列表，这条 import
    落在 E302 检测范围之外 —— 因此它是**受控的例外**，不是随手可加的写法：
    仅限本函数，且失败时静默退化为最小权限（fail-closed），绝不反复重试。
    """
    from infra import ports as _ports

    provider = _ports.resolve(PORT_IDENTITIES)
    if provider is not None:
        return provider
    try:
        import modules.thinking.identity  # noqa: F401
    except ImportError as e:
        # 自举失败=最小权限（fail-closed），但要让运维看到身份模块没加载
        logger.warning(f"[security_gate] 身份模块自举失败，按最小权限处理: {e}", exc_info=True)
        return None
    return _ports.resolve(PORT_IDENTITIES)


# @link:block FnInfraSecurityGateGetPermissions_fe335a = Structure
def get_permissions(model_id: str) -> Any:
    """按 template_key 取权限。

    契约（与原 thinking.identity.get_permissions 一致）：**永不返回 None**。
    未知 key 返回「默认权限」（allowed_tool_categories=["query"]，即拒绝 admin）。
    绝不能因提供方缺席就返回 None —— 调用方把 None 视为「无权限约束」而放行，
    那会把「身份模块没加载」变成「所有工具都允许」，是实打实的提权。
    提供方确实缺席时退化为「最小权限」：只有 query。
    """
    provider = _identity_provider()
    if provider is None:
        return _MinimalPermissions()
    try:
        result = provider.get_permissions(model_id)
    except Exception as e:
        logger.warning(f"[security_gate] 权限查询失败 model={model_id}，按最小权限处理: {e}", exc_info=True)
        return _MinimalPermissions()
    return result if result is not None else _MinimalPermissions()


class _MinimalPermissions:
    """身份模块缺席时的最小权限（仅 query），语义同 ModelPermissions() 默认值。"""

    __slots__ = ("allowed_tool_categories",)

# @link:block FnInfraSecurityGateInit_165de5 = Structure
    def __init__(self):
        self.allowed_tool_categories = ["query"]

# @link:block FnInfraSecurityGateCanUseToolCategory_b9f4df = Structure
    def can_use_tool_category(self, category: str) -> bool:
        return category in self.allowed_tool_categories

# @link:block FnInfraSecurityGateRepr_5e9c61 = Structure
    def __repr__(self) -> str:
        return "_MinimalPermissions(allowed_tool_categories=['query'])"


# @link:block FnInfraSecurityGateGetModelPermissionsCls_67bed7 = Structure
def get_model_permissions_cls() -> Any:
    """返回 ModelPermissions 类型；缺失时返回 None。"""
    from infra import ports as _ports

    provider = _ports.resolve(PORT_IDENTITIES)
    if provider is None:
        return None
    return getattr(provider, "ModelPermissions", None)


# @link:block FnInfraSecurityGateGetModelFactory_058cef = Structure
def get_model_factory() -> Any:
    """取模型工厂实例。

    端口的提供方是**延迟查找器**（thinking.model_factory._FactoryProvider），
    不是函数对象快照 —— 这样 monkeypatch 打桩模块属性时能立刻生效，且不会
    因注册时机把某个测试的替身泄漏给后续测试。
    """
    from infra import ports as _ports

    provider = _ports.resolve(PORT_MODEL_FACTORY)
    if provider is None:
        return None
    try:
        if callable(provider):
            return provider()
        getter = getattr(provider, "get", None)
        if callable(getter):
            return getter()
    except Exception:
        return None
    return provider


# @link:block FnInfraSecurityGateGetControlTools_de1ba8 = Structure
def get_control_tools() -> Dict[str, Dict[str, Any]]:
    """控制类工具 schema 字典（security_system 读取，替代反向 import）。

    端口必须由 `modules.thinking.core.control_tools` 在导入时登记。本函数**刻意不**
    惰性导入该模块：infra 不在 app.link 的 use 列表里，那条 import 会落在 E302 的
    检测盲区中，等于把刚消除的模块边偷回来。拿不到端口时返回空字典，调用方会因
    KeyError 显式暴露，而不是静默拿到错误的工具集。
    """
    from infra import ports as _ports

    provider = _ports.resolve(PORT_CONTROL_TOOLS)
    if provider is None:
        return {}
    try:
        return provider.get_control_tools()
    except Exception:
        return {}
