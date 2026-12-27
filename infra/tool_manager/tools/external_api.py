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
    """检查 URL 是否指向私有/内部 IP（防 SSRF，非 http(s) 或空主机名一律 fail-closed）。"""
    try:
        from urllib.parse import urlparse
        from infra.tool_manager.tools.web_fetch import _is_private_ip as _check
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return True
        hostname = parsed.hostname or ""
        if not hostname:
            return True
        return _check(hostname)
    except Exception as e:
        # SSRF 守卫失败必须 fail-closed：返回 False 会放行内网/元数据地址。
        logger.warning(f"[external_api] SSRF 地址检查失败，拒绝请求 {url}: {e}", exc_info=True)
        return True


def _safe_request(method: str, url: str, *, data=None, headers=None, timeout: int = 30, max_chars: int = 100000, use_request: bool = False):
    """逐跳校验 SSRF 重定向并限制响应体大小，避免 302 绕过与大响应 OOM。"""
    from urllib.parse import urljoin
    import requests

    current_url = url
    current_method = method
    current_data = data
    resp = None
    for _ in range(6):
        if not use_request and current_method == "GET":
            resp = requests.get(
                current_url,
                headers=headers or {},
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            )
        elif not use_request and current_method == "POST":
            resp = requests.post(
                current_url,
                data=current_data,
                headers=headers or {},
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            )
        else:
            resp = requests.request(
                method=current_method,
                url=current_url,
                data=current_data,
                headers=headers or {},
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            )
        if getattr(resp, "status_code", 0) in (301, 302, 303, 307, 308) and (getattr(resp, "headers", None) or {}).get("location"):
            next_url = urljoin(current_url, resp.headers["location"])
            if callable(getattr(resp, "close", None)):
                resp.close()
            if _is_private_ip(next_url):
                raise ValueError(f"禁止重定向到内部/私有网络地址（SSRF 防护）: {next_url}")
            current_url = next_url
            if resp.status_code in (301, 302, 303):
                current_method = "GET"
                current_data = None
            continue
        break
    else:
        raise ValueError("重定向次数过多")

    try:
        max_bytes = max_chars * 4
        truncated = False
        if resp is not None and callable(getattr(resp, "iter_content", None)):
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    buf.extend(chunk[: max(0, max_bytes - len(buf))])
                    truncated = True
                    break
                buf.extend(chunk)
            encoding = getattr(resp, "encoding", None) or getattr(resp, "apparent_encoding", None) or "utf-8"
            raw_text = bytes(buf).decode(encoding, errors="replace")
        else:
            raw_text = str(getattr(resp, "text", "") or "")
    finally:
        if resp is not None and callable(getattr(resp, "close", None)):
            resp.close()

    if len(raw_text) > max_chars:
        truncated = True
    return resp, raw_text[:max_chars], len(raw_text), truncated


# @link:block HTTP_Get_Emit = Emit
@ToolRegistry.register("http_get", description="发送 HTTP GET（同步）。模型链路优先用异步非阻塞的 web_fetch；本工具保留给同步调用场景。", params={
    "url": "请求的 URL",
    "headers": "可选，请求头（JSON 格式字符串）",
    "timeout": "可选，超时秒数（默认30）",
}, risk_level="LOW", category="query")
def http_get(url: str, headers: Optional[str] = None, timeout: Optional[int] = 30) -> Dict[str, Any]:
    """发送 HTTP GET 请求"""
    if not url: return {"error": "URL 不能为空"}
    from infra.private_isolation import is_protected_private_url
    if is_protected_private_url(url): return {"error": "[私聊隔离拦截] 禁止访问受保护私聊只读端点"}
    if _is_private_ip(url): return {"error": "禁止访问内部/私有网络地址（SSRF 防护）"}
    timeout = max(5, min(timeout or 30, 120))
    try:
        import requests
        parsed_headers = {}
        if headers:
            import json
            try: parsed_headers = json.loads(headers)
            except json.JSONDecodeError: return {"error": "headers 不是有效的 JSON"}
        resp, content, content_length, _ = _safe_request("GET", url, headers=parsed_headers, timeout=timeout)
        return {"success": resp.ok, "status_code": resp.status_code, "url": resp.url, "content": content, "content_type": resp.headers.get("content-type", ""), "content_length": content_length}
    except requests.exceptions.Timeout: return {"error": f"请求超时（{timeout}秒）", "url": url}
    except requests.exceptions.ConnectionError as e: return {"error": f"连接失败: {e}"}
    except Exception as e: return {"error": str(e)}


# @link:block FnInfraToolManagerToolsExternalApiHttpPost_38b5a1 = Structure
@ToolRegistry.register("http_post", description="发送 HTTP POST（同步）。模型链路优先用异步非阻塞的 web_fetch。", params={
    "url": "请求的 URL",
    "data": "可选，请求体数据",
    "headers": "可选，请求头（JSON 格式字符串）",
    "timeout": "可选，超时秒数（默认30）",
}, risk_level="MEDIUM", category="mutation")
def http_post(url: str, data: Optional[str] = None, headers: Optional[str] = None, timeout: Optional[int] = 30) -> Dict[str, Any]:
    """发送 HTTP POST 请求"""
    if not url: return {"error": "URL 不能为空"}
    from infra.private_isolation import is_protected_private_url
    if is_protected_private_url(url): return {"error": "[私聊隔离拦截] 禁止访问受保护私聊只读端点"}
    if _is_private_ip(url): return {"error": "禁止访问内部/私有网络地址（SSRF 防护）"}
    timeout = max(5, min(timeout or 30, 120))
    try:
        import requests
        parsed_headers = {}
        if headers:
            import json
            try: parsed_headers = json.loads(headers)
            except json.JSONDecodeError: return {"error": "headers 不是有效的 JSON"}
        resp, content, content_length, _ = _safe_request("POST", url, data=data, headers=parsed_headers, timeout=timeout)
        return {"success": resp.ok, "status_code": resp.status_code, "url": resp.url, "content": content, "content_type": resp.headers.get("content-type", ""), "content_length": content_length}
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
        resp, content, content_length, truncated = _safe_request(
            method, url, data=data, headers=parsed_headers, timeout=timeout, use_request=True,
        )
        return {
            "success": resp.ok,
            "status_code": resp.status_code,
            "method": method,
            "url": resp.url,
            "content": content,
            "content_type": resp.headers.get("content-type", ""),
            "content_length": content_length,
            "truncated": truncated,
        }
    except Exception as e:
        return {"error": f"{method} {url} 失败: {e}"}
