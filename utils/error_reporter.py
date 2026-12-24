"""
统一错误报告模块（通用层，原 modules/management/core/error_reporter）。

提供:
- ErrorReport: 结构化错误报告数据
- report_error: 统一错误上报入口
- report_exception: 异常对象快捷上报
- report_api_error: HTTP/API 错误快捷上报

注意: 此模块仅做结构化日志，不依赖 ErrorBus。
如需推送到 WebSocket，请直接调用 error_bus.report_error()。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional
import traceback

from utils.logger import setup_logger

logger = setup_logger("error_reporter")


@dataclass
class ErrorReport:
    timestamp: str
    source: str
    module: str
    function: str
    error_type: str
    message: str
    context: Dict[str, Any] = field(default_factory=dict)
    stack: str = ""
    severity: str = "ERROR"
    code: str = ""


class ErrorReporter:
    """结构化错误报告器 — 仅写入日志，不涉及 ErrorBus/WS。"""

# @link:block FnUtilsErrorReporterInit_abbbf0 = Structure
    def __init__(self):
        self.logger = logger

# @link:block FnUtilsErrorReporterReport_a3729a = Structure
    def report(self, report: ErrorReport) -> None:
        payload = asdict(report)
        try:
            self.logger.error("[ERROR_REPORT] %s", payload)
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as e:
            logger.warning(f"错误报告结构化序列化失败: {e}")
            try:
                self.logger.error("[ERROR_REPORT] %s", str(payload))
            except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as e:
                logger.debug("错误报告字符串序列化也失败: %s", e)


_reporter = ErrorReporter()


# @link:block FnUtilsErrorReporterBuildReport_bb1f42 = Structure
def _build_report(
    error: Exception,
    *,
    source: str,
    module: str,
    function: str,
    context: Optional[Dict[str, Any]] = None,
    severity: str = "ERROR",
    code: str = "",
) -> ErrorReport:
    return ErrorReport(
        timestamp=datetime.now().isoformat(),
        source=source,
        module=module,
        function=function,
        error_type=type(error).__name__,
        message=str(error),
        context=context or {},
        stack=traceback.format_exc(),
        severity=severity,
        code=code,
    )


# @link:block FnUtilsErrorReporterReportError_2b4690 = Structure
def report_error(
    error: Exception,
    *,
    source: str,
    module: str,
    function: str,
    context: Optional[Dict[str, Any]] = None,
    severity: str = "ERROR",
    code: str = "",
) -> None:
    _reporter.report(
        _build_report(
            error,
            source=source,
            module=module,
            function=function,
            context=context,
            severity=severity,
            code=code,
        )
    )


# @link:block FnUtilsErrorReporterReportException_fdcac9 = Structure
def report_exception(
    error: Exception,
    module: str,
    function: str,
    context: Optional[Dict[str, Any]] = None,
    source: str = "exception",
    severity: str = "ERROR",
    code: str = "",
) -> None:
    report_error(
        error,
        source=source,
        module=module,
        function=function,
        context=context,
        severity=severity,
        code=code,
    )


# @link:block FnUtilsErrorReporterReportApiError_cf84e8 = Structure
def report_api_error(
    error: Exception,
    module: str,
    function: str,
    status_code: Optional[int] = None,
    request: Optional[Dict[str, Any]] = None,
    response: Optional[Dict[str, Any]] = None,
    source: str = "api",
) -> None:
    context: Dict[str, Any] = {}
    if status_code is not None:
        context["status_code"] = status_code
    if request is not None:
        context["request"] = request
    if response is not None:
        context["response"] = response
    report_error(
        error,
        source=source,
        module=module,
        function=function,
        context=context,
        severity="ERROR",
        code=str(status_code) if status_code is not None else "",
    )
