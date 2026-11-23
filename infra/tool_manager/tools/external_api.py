# @link:block External_API_Guard = Guard
"""
外部 API 工具 — HTTP GET/POST 与通用外部 API 调用
"""
from typing import Dict, Any, Optional
import socket
import ipaddress

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("external_api")


# @link:block FnInfraToolManagerToolsExternalApiIsPrivateIp_897066 = Structure
def _is_private_ip(url: str) -> bool:
    """检查 URL 是否指向私有/内部 IP（防 SSRF）。

    与 web_fetch 共用同一套口径：不要直接用 ip.is_reserved（会把公网保留段
    误判为内网），IPv6 也只认 ULA / link-local。
    """
    try:
        from urllib.parse import urlparse
        from infra.tool_manager.tools.web_fetch import _is_private_ip as _check
        hostname = urlparse(url).hostname or ""
        if hostname:
            return _check(hostname)
        return False
    except Exception:
        return False


# @link:block HTTP_Get_Emit = Emit
@ToolRegistry.register("http_get", description="发送 HTTP GET（同步）。模型链路优先用异步非阻塞的 web_fetch；本工具保留给同步调用场景。", params={
    "url": "请求的 URL",
    "headers": "可选，请求头（JSON 格式字符串）",
    "timeout": "可选，超时秒数（默认30）",
}, risk_level="LOW", category="query")
def http_get(url: str, headers: Optional[str] = None, timeout: Optional[int] = 30) -> Dict[str, Any]:
    """发送 HTTP GET 请求"""
    if not url: return {"error": "URL 不能为空"}
    if _is_private_ip(url): return {"error": "禁止访问内部/私有网络地址（SSRF 防护）"}
    timeout = max(5, min(timeout or 30, 120))
    try:
        import requests
        parsed_headers = {}
        if headers:
            import json
            try: parsed_headers = json.loads(headers)
            except json.JSONDecodeError: return {"error": "headers 不是有效的 JSON"}
        resp = requests.get(url, headers=parsed_headers, timeout=timeout, allow_redirects=True)
        content = resp.text[:100000]
        return {"success": resp.ok, "status_code": resp.status_code, "url": resp.url, "content": content, "content_type": resp.headers.get("content-type", ""), "content_length": len(resp.text)}
    except requests.exceptions.Timeout: return {"error": f"请求超时（{timeout}秒）", "url": url}
    except requests.exceptions.ConnectionError as e: return {"error": f"连接失败: {e}"}
    except Exception as e: return {"error": str(e)}


# @link:block FnInfraToolManagerToolsExternalApiHttpPost_38b5a1 = Structure
@ToolRegistry.register("http_post", description="发送 HTTP POST（同步）。模型链路优先用异步非阻塞的 web_fetch。", params={
    "url": "请求的 URL",
    "data": "可选，请求体数据",
    "headers": "可选，请求头（JSON 格式字符串）",
    "timeout": "可选，超时秒数（默认30）",
}, risk_level="LOW", category="query")
def http_post(url: str, data: Optional[str] = None, headers: Optional[str] = None, timeout: Optional[int] = 30) -> Dict[str, Any]:
    """发送 HTTP POST 请求"""
    if not url: return {"error": "URL 不能为空"}
    if _is_private_ip(url): return {"error": "禁止访问内部/私有网络地址（SSRF 防护）"}
    timeout = max(5, min(timeout or 30, 120))
    try:
        import requests
        parsed_headers = {}
        if headers:
            import json
            try: parsed_headers = json.loads(headers)
            except json.JSONDecodeError: return {"error": "headers 不是有效的 JSON"}
        resp = requests.post(url, data=data, headers=parsed_headers, timeout=timeout, allow_redirects=True)
        content = resp.text[:100000]
        return {"success": resp.ok, "status_code": resp.status_code, "url": resp.url, "content": content, "content_type": resp.headers.get("content-type", ""), "content_length": len(resp.text)}
    except requests.exceptions.Timeout: return {"error": f"请求超时（{timeout}秒）", "url": url}
    except requests.exceptions.ConnectionError as e: return {"error": f"连接失败: {e}"}
    except Exception as e: return {"error": str(e)}


# @link:block FnInfraToolManagerToolsExternalApiCallExternalApi_143d8b = Structure
@ToolRegistry.register("call_external_api", description=(
    "调用外部 API（HIGH 风险，由外层安全门决定是否审批）。"
    "真正按 method 发送 GET/POST/PUT/PATCH/DELETE，不会静默改成 POST。"
), params={
    "url": "API 请求 URL",
    "method": "可选，HTTP 方法（默认 GET）：GET/POST/PUT/PATCH/DELETE",
    "data": "可选，请求体（字符串，通常为 JSON）",
    "headers": "可选，请求头（JSON 格式字符串）",
    "timeout": "可选，超时秒数（默认 30）",
}, risk_level="HIGH", category="admin")
def call_external_api(url: str, method: str = "GET", data: Optional[str] = None,
                      headers: Optional[str] = None,
                      timeout: Optional[int] = 30) -> Dict[str, Any]:
    """调用外部 API — 按真实 method 发请求（修复 PUT/PATCH/DELETE 被改 POST）"""
    if not url:
        return {"error": "URL 不能为空"}
    if _is_private_ip(url):
        return {"error": "禁止访问内部/私有网络地址（SSRF 防护）"}
    method = method.upper().strip()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return {"error": f"不支持的 HTTP 方法: {method}"}
    try:
        timeout = max(5, min(int(timeout or 30), 120))
    except (TypeError, ValueError):
        timeout = 30
    parsed_headers: Dict[str, Any] = {}
    if headers:
        import json
        try:
            parsed_headers = json.loads(headers)
        except json.JSONDecodeError:
            return {"error": "headers 不是有效的 JSON"}

    try:
        import requests
        resp = requests.request(
            method=method, url=url, data=data,
            headers=parsed_headers, timeout=timeout, allow_redirects=True,
        )
        content = resp.text[:100000]
        return {
            "success": resp.ok,
            "status_code": resp.status_code,
            "method": method,
            "url": resp.url,
            "content": content,
            "content_type": resp.headers.get("content-type", ""),
            "content_length": len(resp.text),
            "truncated": len(resp.text) > 100000,
        }
    except Exception as e:
        return {"error": f"{method} {url} 失败: {e}"}
