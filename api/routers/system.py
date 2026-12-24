"""
系统路由 — 根路径、A2A Agent Card、可观测性 Trace、健康检查、系统体检与版本更新
"""
import asyncio
import sys
from pathlib import Path
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from infra.errors import ErrorCode, error_response
from utils.logger import setup_logger

logger = setup_logger("api_main")
router = APIRouter()

_GITHUB_REPO = "15087312/cortex_agent"


def _api_main_mod():
    import api.main as _api_main

    return _api_main


# @link:block FnApiMainRoot_b7e90a = Structure
@router.get("/")
async def root():
    """根路径"""
    m = _api_main_mod()
    return {
        "success": True,
        "data": {
            "name": "Humanoid AGI",
            "version": m._CORTEX_VERSION,
            "status": "running",
            "storage_path": getattr(m.settings, "storage_path", "") or "",
        },
    }


# @link:block FnApiMainA2aAgentCard_61a103 = Structure
@router.get("/.well-known/agent.json")
async def a2a_agent_card(request: Request):
    """标准 A2A (Agent2Agent) Agent Card 发现端点。

    架构边界声明：
    - 进程内紧耦合多角色协作走 CognitiveBlackboard + ContextSlicer；
    - 外部工具与数据源接入走 MCP（stdio / SSE / Streamable HTTP）；
    - 跨服务 / 跨组织智能体发现与任务委托遵循 A2A Agent Card 规范。
    """
    m = _api_main_mod()
    base_url = str(request.base_url).rstrip("/")
    skills_list = [
        {
            "id": "multi-agent-orchestration",
            "name": "Multi-Agent Orchestration",
            "description": "Event-driven CognitiveBlackboard & ContextSlicer (Large -> Supervisor -> Expert) with durable SQLite WAL checkpoints.",
            "tags": ["orchestration", "blackboard", "checkpoint", "hitl"],
        },
        {
            "id": "hybrid-knowledge-rag",
            "name": "Hybrid Knowledge RAG & Causal Memory",
            "description": "SQLite FTS5 BM25 + FAISS dense vector retrieval fused via RRF (k=60), plus structured episodic & causal memory.",
            "tags": ["rag", "hybrid-search", "rrf", "memory"],
        },
        {
            "id": "mcp-tool-execution",
            "name": "MCP & Sandboxed Tool Execution",
            "description": "Progressive tool disclosure (core_only + Hybrid tools_search), multi-transport MCP hot-swap, fail-closed gate & Docker sandbox.",
            "tags": ["mcp", "tools", "sandbox", "security"],
        },
    ]
    try:
        skills_root = Path(__file__).resolve().parents[2] / "skills"
        if skills_root.is_dir():
            for skill_md in sorted(skills_root.glob("*/SKILL.md"))[:20]:
                sid = skill_md.parent.name
                skills_list.append(
                    {
                        "id": f"skill:{sid}",
                        "name": sid,
                        "description": f"Progressive disclosure skill loaded from skills/{sid}/SKILL.md",
                        "tags": ["skill", "progressive-disclosure"],
                    }
                )
    except OSError as _exc:
        logger.warning("[a2a_agent_card] 扫描 skills 目录失败: %s", _exc)

    return {
        "name": "Cortex Agent",
        "description": "Production-oriented Multi-Agent Runtime & Harness (Context Engineering, MCP, OTel GenAI, Fail-Closed Sandbox, Evals-as-Code).",
        "url": base_url,
        "version": m._CORTEX_VERSION,
        "protocolVersion": "0.2.6",
        "capabilities": {
            "streaming": True,
            "pushNotifications": False,
            "stateTransitionHistory": True,
        },
        "defaultInputModes": ["text/plain", "application/json", "image/jpeg"],
        "defaultOutputModes": ["text/plain", "text/event-stream", "application/json"],
        "skills": skills_list,
        "endpoints": {
            "sse": f"{base_url}/stream/sse/{{session_id}}",
            "websocket": f"{base_url}/stream/ws/{{session_id}}",
            "observability": f"{base_url}/observability/traces",
            "health": f"{base_url}/health",
        },
        "protocols": {
            "intra_process": "CognitiveBlackboard + ContextSlicer",
            "tool_data_layer": "MCP (stdio / SSE / Streamable HTTP)",
            "cross_service": "A2A Agent Card (/.well-known/agent.json)",
        },
    }


# @link:block FnApiMainListObservabilityTraces_30a101 = Structure
@router.get("/observability/traces")
async def list_observability_traces(limit: int = Query(50, ge=1, le=500)):
    """查询最近 Agent Trace 聚合列表（延迟 / TTFT / Token / KV-Cache 命中率 / 估算费用）。"""
    from infra.observability.otel_tracer import get_tracer

    tracer = get_tracer()
    items = tracer.store.list_traces(limit=limit) if tracer.store is not None else []
    return {"success": True, "data": {"items": items, "count": len(items)}}


# @link:block FnApiMainGetObservabilityTrace_30a102 = Structure
@router.get("/observability/traces/{trace_id}")
async def get_observability_trace(trace_id: str):
    """查询单条 Trace 的完整有序 Span 瀑布树。"""
    from infra.observability.otel_tracer import get_tracer

    tracer = get_tracer()
    detail = tracer.store.get_trace(trace_id) if tracer.store is not None else None
    if detail is None:
        return JSONResponse(
            status_code=404,
            content=error_response(ErrorCode.NOT_FOUND, f"Trace 不存在: {trace_id}").model_dump(),
        )
    return {"success": True, "data": detail}


# @link:block FnApiMainHealthCheck_e7c568 = Structure
@router.get("/health")
async def health_check():
    """健康检查 — 验证关键依赖"""
    m = _api_main_mod()
    checks = {}
    all_healthy = True
    checks["version"] = m._CORTEX_VERSION

    try:
        from modules.thinking.model_factory import get_model_factory

        ready = bool(get_model_factory().is_ready)
        checks["model_manager"] = "ok" if ready else "not_initialized"
        if not ready:
            all_healthy = False
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug("健康检查: 模型管理器不可用: %s", e)
        checks["model_manager"] = "unavailable"
        all_healthy = False

    try:
        from modules.database.connection import get_db_manager
        from sqlalchemy import text

        with get_db_manager().get_session() as session:
            session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as e:
        logger.debug("健康检查: 数据库不可用: %s", e)
        checks["database"] = "unavailable"
        all_healthy = False

    status = "healthy" if all_healthy else "degraded"
    return {
        "success": True,
        "data": {"status": status, "checks": checks, "version": m._CORTEX_VERSION},
    }


# ── 检查更新：GitHub 最新 release 版本号（服务端代理，规避浏览器 CORS 与 API 限流）──

# @link:block FnApiMainParseTagVersion_49b302 = Structure
def _parse_tag_version(tag: str) -> str:
    """从 tag 提取版本号（去 v 前缀）：'v2.4.0' → '2.4.0'"""
    return (tag or "").strip().lstrip("vV").strip()


# @link:block FnApiMainCmpVersions_948c72 = Structure
def _cmp_versions(a: str, b: str) -> int:
    """x.y.z 数值分段比较：a>b 返回 1，a<b 返回 -1，相等返回 0"""

    # @link:block FnApiMainParts_32aeab = Structure
    def parts(v: str):
        return [int(p) if p.isdigit() else 0 for p in (v or "").split(".")]

    pa, pb = parts(a), parts(b)
    for i in range(max(len(pa), len(pb))):
        x = pa[i] if i < len(pa) else 0
        y = pb[i] if i < len(pb) else 0
        if x != y:
            return 1 if x > y else -1
    return 0


# @link:block FnApiMainFetchLatestReleaseVersion_0d2b3a = Structure
def _fetch_latest_release_version(timeout: float = 8.0) -> dict:
    """获取 GitHub 最新 release 版本。

    优先用 releases/latest 页面重定向（不受 REST API 60次/小时限流），
    失败再回退 GitHub API。
    """
    import requests as _requests

    try:
        r = _requests.get(
            f"https://github.com/{_GITHUB_REPO}/releases/latest",
            allow_redirects=False,
            timeout=timeout,
            headers={"User-Agent": "cortex-agent-update-check"},
        )
        loc = r.headers.get("Location", "") or ""
        if r.status_code in (301, 302, 303, 307, 308) and "/tag/" in loc:
            tag = loc.rstrip("/").rsplit("/tag/", 1)[-1]
            version = _parse_tag_version(tag)
            if version:
                return {
                    "latest": version,
                    "url": f"https://github.com/{_GITHUB_REPO}/releases/tag/{tag}",
                    "source": "redirect",
                }
    except Exception as e:
        logger.debug(f"检查更新: 重定向方式失败: {e}")

    try:
        r = _requests.get(
            f"https://api.github.com/repos/{_GITHUB_REPO}/releases/latest",
            timeout=timeout,
            headers={"User-Agent": "cortex-agent-update-check", "Accept": "application/vnd.github+json"},
        )
        if r.ok:
            j = r.json()
            tag = j.get("tag_name") or ""
            version = _parse_tag_version(tag)
            if version:
                return {
                    "latest": version,
                    "url": j.get("html_url") or f"https://github.com/{_GITHUB_REPO}/releases/latest",
                    "source": "api",
                }
    except Exception as e:
        logger.debug(f"检查更新: API 方式失败: {e}")

    raise RuntimeError("无法获取最新版本（GitHub 不可达或无发布）")


# @link:block FnApiMainSystemDoctor_56ed94 = Structure
@router.get("/system/doctor")
async def system_doctor():
    """前置自检 — ffmpeg/原生依赖/密钥/权重逐项体检（放到线程池避免阻塞事件循环）"""
    from api.doctor import run_doctor

    return await asyncio.to_thread(run_doctor)


# @link:block FnApiMainSystemLicenses_ec62ec = Structure
@router.get("/system/licenses")
async def system_licenses():
    """第三方许可声明（含 GPL ffmpeg 源码获取告知）— SVG 打包态从 _MEIPASS 读，开发态从项目根读"""
    candidates = []
    base = getattr(sys, "_MEIPASS", "")
    if base:
        candidates.append(Path(base) / "THIRD_PARTY_LICENSES.md")
    candidates.append(Path(__file__).resolve().parents[2] / "THIRD_PARTY_LICENSES.md")
    for p in candidates:
        if p.is_file():
            return {"success": True, "data": {"content": p.read_text(encoding="utf-8")}}
    return JSONResponse(
        status_code=404,
        content={
            "success": False,
            "error": {"code": "LICENSES_NOT_FOUND", "message": "未找到许可声明文件"},
        },
    )


# @link:block FnApiMainSystemLegal_46040a = Structure
@router.get("/system/legal")
async def system_legal():
    """法律声明与免责条款（纯本地工具声明，不提供任何 AI 服务）"""
    candidates = []
    base = getattr(sys, "_MEIPASS", "")
    if base:
        candidates.append(Path(base) / "LEGAL_NOTICE.md")
    candidates.append(Path(__file__).resolve().parents[2] / "LEGAL_NOTICE.md")
    for p in candidates:
        if p.is_file():
            return {"success": True, "data": {"content": p.read_text(encoding="utf-8")}}
    return JSONResponse(
        status_code=404,
        content={
            "success": False,
            "error": {"code": "LEGAL_NOTICE_NOT_FOUND", "message": "未找到法律声明文件"},
        },
    )


# @link:block FnApiMainLatestVersion_39b804 = Structure
@router.get("/system/latest-version")
async def latest_version():
    """检查更新 — 比较 GitHub 最新 release 与当前版本"""
    m = _api_main_mod()
    cur = m._CORTEX_VERSION.lstrip("vV")
    try:
        info = await asyncio.to_thread(m._fetch_latest_release_version)
    except Exception as e:
        return JSONResponse(
            status_code=502,
            content={
                "success": False,
                "error": {"code": "UPDATE_CHECK_FAILED", "message": str(e)},
                "data": {"current": cur},
            },
        )
    latest = info["latest"]
    return {
        "success": True,
        "data": {
            "current": cur,
            "latest": latest,
            "update_available": _cmp_versions(latest, cur) > 0,
            "release_url": info.get("url", ""),
            "source": info.get("source", ""),
        },
    }
