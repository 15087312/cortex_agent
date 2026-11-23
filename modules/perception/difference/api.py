"""差异检测 REST API — 通过 FastAPI 路由暴露差异查询/启停控制"""
from fastapi import Depends, APIRouter, Query, Path
from infra.auth import require_api_key

from infra.errors import AppError, ErrorCode
from modules.perception.difference import get_detector, get_heartbeat, get_screen_diff_source

router = APIRouter(prefix="/differences", tags=["差异检测"],
    dependencies=[Depends(require_api_key)],
)


# @link:block FnModulesPerceptionDifferenceApiGetDetectorStatus_81cb00 = Structure
@router.get("/status")
async def get_detector_status():
    """获取检测器 + 心跳的状态信息"""
    detector = get_detector()
    heartbeat = get_heartbeat()
    return {
        "success": True,
        "data": {
            "detector": detector.get_status(),
            "heartbeat": heartbeat.get_status(),
        },
    }


# @link:block FnModulesPerceptionDifferenceApiGetActiveDifferences_c851bd = Structure
@router.get("/active")
async def get_active_differences(
    # 获取活跃差异列表（支持来源类型/强度过滤）
    source_type: str = Query(default=None, description="源类型过滤"),
    min_intensity: float = Query(default=0.0, ge=0, le=100, description="最低强度"),
    limit: int = Query(default=50, ge=1, le=200, description="返回数量限制"),
):
    detector = get_detector()
    differences = detector.get_active(
        source_type=source_type,
        min_intensity=min_intensity,
        limit=limit,
    )
    return {
        "success": True,
        "data": {
            "differences": differences,
            "count": len(differences),
        },
    }


# @link:block FnModulesPerceptionDifferenceApiGetDifferenceHistory_91e521 = Structure
@router.get("/history")
async def get_difference_history(
    # 获取历史差异记录
    limit: int = Query(default=100, ge=1, le=500, description="返回数量限制"),
):
    detector = get_detector()
    history = detector.get_history(limit=limit)
    return {
        "success": True,
        "data": {
            "history": history,
            "count": len(history),
        },
    }


# @link:block FnModulesPerceptionDifferenceApiGetDifference_a628b2 = Structure
@router.get("/{diff_id}")
async def get_difference(diff_id: str = Path(..., description="差异 ID")):
    """根据 ID 获取单个差异详情"""
    detector = get_detector()
    diff = detector.repository.get_by_id(diff_id)
    if not diff:
        raise AppError(ErrorCode.NOT_FOUND, f"差异 {diff_id} 不存在")
    return {"success": True, "data": diff}


# @link:block FnModulesPerceptionDifferenceApiListSources_5ef02b = Structure
@router.get("/sources/list")
async def list_sources():
    """列出所有已注册的差异源"""
    detector = get_detector()
    return {
        "success": True,
        "data": {
            "sources": detector.registry.list_sources(),
        },
    }


# @link:block FnModulesPerceptionDifferenceApiEnableSource_9239d3 = Structure
@router.post("/sources/{source_type}/enable")
async def enable_source(source_type: str = Path(..., description="源类型")):
    """启用指定差异源"""
    detector = get_detector()
    ok = detector.registry.enable(source_type)
    if not ok:
        raise AppError(ErrorCode.NOT_FOUND, f"差异源 {source_type} 不存在")
    return {"success": True, "data": {"message": f"差异源 {source_type} 已启用"}}


# @link:block FnModulesPerceptionDifferenceApiDisableSource_56a734 = Structure
@router.post("/sources/{source_type}/disable")
async def disable_source(source_type: str = Path(..., description="源类型")):
    """禁用指定差异源"""
    detector = get_detector()
    ok = detector.registry.disable(source_type)
    if not ok:
        raise AppError(ErrorCode.NOT_FOUND, f"差异源 {source_type} 不存在")
    return {"success": True, "data": {"message": f"差异源 {source_type} 已禁用"}}


# @link:block FnModulesPerceptionDifferenceApiTriggerScan_e1e3c0 = Structure
@router.post("/scan")
async def trigger_scan():
    """手动触发一次差异扫描（用于调试）"""
    detector = get_detector()
    differences = detector.scan()
    return {
        "success": True,
        "data": {
            "differences_found": len(differences),
            "differences": [d.to_dict() for d in differences[:20]],
        },
    }


# @link:block FnModulesPerceptionDifferenceApiGetHeartbeatStatus_6a39b3 = Structure
@router.get("/heartbeat/status")
async def get_heartbeat_status():
    """获取存在心跳的状态"""
    heartbeat = get_heartbeat()
    return {"success": True, "data": heartbeat.get_status()}


# ── MCP 屏幕差异源 ──


# @link:block FnModulesPerceptionDifferenceApiGetScreenDiffSourceStatus_46a9f7 = Structure
@router.get("/screen-diff/status")
async def get_screen_diff_source_status():
    """获取 MCP 屏幕差异源的状态和统计"""
    source = get_screen_diff_source()
    return {"success": True, "data": source.get_stats()}


# @link:block FnModulesPerceptionDifferenceApiStartScreenDiffSource_7ba06f = Structure
@router.post("/screen-diff/start")
async def start_screen_diff_source():
    """启动屏幕差异检测"""
    source = get_screen_diff_source()
    source.start()
    return {"success": True, "data": {"message": "屏幕差异源已启动", "stats": source.get_stats()}}


# @link:block FnModulesPerceptionDifferenceApiStopScreenDiffSource_a5def4 = Structure
@router.post("/screen-diff/stop")
async def stop_screen_diff_source():
    """停止屏幕差异检测"""
    source = get_screen_diff_source()
    source.stop()
    return {"success": True, "data": {"message": "屏幕差异源已停止"}}


# @link:block FnModulesPerceptionDifferenceApiRestartScreenDiffSource_9cec48 = Structure
@router.post("/screen-diff/restart")
async def restart_screen_diff_source():
    """重启屏幕差异检测"""
    source = get_screen_diff_source()
    source.stop()
    source.start()
    return {"success": True, "data": {"message": "屏幕差异源已重启", "stats": source.get_stats()}}


# @link:block FnModulesPerceptionDifferenceApiCaptureScreenSnapshot_eb6b65 = Structure
@router.post("/screen-diff/capture")
async def capture_screen_snapshot():
    """手动截取当前屏幕，返回帧差检测结果"""
    source = get_screen_diff_source()
    data = source.capture()
    return {
        "success": True,
        "data": {
            "result": data,
            "stats": source.get_stats(),
        },
    }


# @link:block FnModulesPerceptionDifferenceApiGetScreenScreenshot_396225 = Structure
@router.post("/screen-diff/screenshot")
async def get_screen_screenshot():
    """截取当前屏幕并返回 base64 编码的图像"""
    source = get_screen_diff_source()
    data = source.capture_screenshot()
    return {
        "success": True,
        "data": data,
    }
