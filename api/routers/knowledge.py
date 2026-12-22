"""
知识库路由（文档 RAG，独立于事件记忆）
"""
import asyncio
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from infra.errors import ErrorCode, error_response
from utils.logger import setup_logger

logger = setup_logger("api_main")
router = APIRouter()


class KnowledgeIngestRequest(BaseModel):
    path: str = ""  # 空 = 按 KNOWLEDGE_ROOTS 白名单全量增量摄取


class KnowledgeSearchRequest(BaseModel):
    query: str = ""
    top_k: int = 5
    path_prefix: str = ""


class KnowledgeReindexRequest(BaseModel):
    full: bool = False


# @link:block FnApiMainKbService_82c9fe = Structure
def _kb_service():
    """知识库门面（惰性导入：请求到来时才引入 knowledge 依赖链）"""
    from modules.knowledge.service import get_knowledge_service

    return get_knowledge_service()


# @link:block FnApiMainListKnowledgeDocs_e38e04 = Structure
@router.get("/knowledge/docs")
async def list_knowledge_docs(limit: int = 50, offset: int = 0):
    """列出已入库的知识文档（标题/路径/块数/更新时间）"""
    try:
        docs = await asyncio.to_thread(_kb_service().list_docs, max(1, min(200, limit)), max(0, offset))
    except Exception as e:
        logger.error(f"知识库文档列表读取失败: {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"读取失败: {e}").model_dump())
    return {"success": True, "data": {"documents": docs, "count": len(docs)}}


# @link:block FnApiMainIngestKnowledge_229389 = Structure
@router.post("/knowledge/ingest")
async def ingest_knowledge(body: KnowledgeIngestRequest = None):
    """摄取文件或目录（路径必须在 KNOWLEDGE_ROOTS 白名单内；空则全量增量）"""
    path = ((body.path if body else "") or "").strip()
    try:
        result = await asyncio.to_thread(_kb_service().ingest, path)
    except Exception as e:
        logger.error(f"知识库摄取失败: {path} - {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"摄取失败: {e}").model_dump())
    if result.get("error"):
        return JSONResponse(status_code=422, content=error_response(ErrorCode.VALIDATION_ERROR, result["error"]).model_dump())
    return {"success": True, "data": result}


# @link:block FnApiMainDeleteKnowledgeDoc_daada1 = Structure
@router.delete("/knowledge/docs/{doc_id}")
async def delete_knowledge_doc(doc_id: str):
    """删除知识文档（连带片段与向量）"""
    try:
        result = await asyncio.to_thread(_kb_service().delete, doc_id)
    except Exception as e:
        logger.error(f"知识库删除失败: {doc_id} - {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"删除失败: {e}").model_dump())
    if not result.get("deleted"):
        return JSONResponse(status_code=404, content=error_response(ErrorCode.NOT_FOUND, result.get("reason", "文档不存在")).model_dump())
    return {"success": True, "data": result}


# @link:block FnApiMainSearchKnowledge_2ddee2 = Structure
@router.post("/knowledge/search")
async def search_knowledge(body: KnowledgeSearchRequest):
    """知识检索（调试/前端用；模型侧走 knowledge_search 工具）"""
    query = (body.query or "").strip()
    if not query:
        return JSONResponse(status_code=422, content=error_response(ErrorCode.VALIDATION_ERROR, "query 不能为空").model_dump())
    try:
        hits = await asyncio.to_thread(_kb_service().search, query, body.top_k, body.path_prefix.strip())
    except Exception as e:
        logger.error(f"知识库检索失败: {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"检索失败: {e}").model_dump())
    return {"success": True, "data": {"hits": hits, "count": len(hits)}}


# @link:block FnApiMainReindexKnowledge_dcfe3f = Structure
@router.post("/knowledge/reindex")
async def reindex_knowledge(body: KnowledgeReindexRequest = None):
    """重建索引：full=false 按哈希增量；full=true 清空向量整库重嵌"""
    full = bool(body.full) if body else False
    try:
        result = await asyncio.to_thread(_kb_service().reindex, full)
    except Exception as e:
        logger.error(f"知识库重建失败: {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"重建失败: {e}").model_dump())
    return {"success": True, "data": result}


# @link:block FnApiMainKnowledgeStats_e291d6 = Structure
@router.get("/knowledge/stats")
async def knowledge_stats():
    """知识库统计：文档数 / 片段数 / 索引大小 / 维度 / 白名单根"""
    try:
        stats = await asyncio.to_thread(_kb_service().stats)
    except Exception as e:
        logger.error(f"知识库统计失败: {e}")
        return JSONResponse(status_code=500, content=error_response(ErrorCode.INTERNAL_ERROR, f"统计失败: {e}").model_dump())
    return {"success": True, "data": stats}
