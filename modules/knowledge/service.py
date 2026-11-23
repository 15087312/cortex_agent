"""知识库门面 — 工具层与 REST 的唯一入口

工具层（infra.tool_manager）通过 service_registry 能力 "knowledge_base" 拿到本对象，
不直接 import modules；这样保持 infra → modules 的单向依赖倒置约定。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from config.settings import settings
from utils.logger import setup_logger
from modules.knowledge.ingestor import KnowledgeIngestor
from modules.knowledge.retrieval import KnowledgeRetrieval, should_retrieve
from modules.knowledge.store import KnowledgeStore, is_enabled

logger = setup_logger("knowledge_service")


class KnowledgeService:
    """知识库门面（检索 / 摄取 / 列举 / 删除 / 统计）"""

# @link:block FnModulesKnowledgeServiceInit_d51098 = Structure
    def __init__(
        self,
        store: Optional[KnowledgeStore] = None,
        ingestor: Optional[KnowledgeIngestor] = None,
        retrieval: Optional[KnowledgeRetrieval] = None,
    ):
        self._store = store
        self._ingestor = ingestor
        self._retrieval = retrieval

# @link:block FnModulesKnowledgeServiceStore_e2a1fc = Structure
    @property
    def store(self) -> KnowledgeStore:
        if self._store is None:
            self._store = KnowledgeStore.get_instance()
        return self._store

# @link:block FnModulesKnowledgeServiceIngestor_e8563b = Structure
    @property
    def ingestor(self) -> KnowledgeIngestor:
        if self._ingestor is None:
            self._ingestor = KnowledgeIngestor(store=self.store)
        return self._ingestor

# @link:block FnModulesKnowledgeServiceRetrieval_2834c2 = Structure
    @property
    def retrieval(self) -> KnowledgeRetrieval:
        if self._retrieval is None:
            self._retrieval = KnowledgeRetrieval(store=self.store)
        return self._retrieval

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

# @link:block FnModulesKnowledgeServiceSearch_b4fd43 = Structure
    def search(self, query: str, top_k: Optional[int] = None, path_prefix: str = "") -> List[Dict[str, Any]]:
        if not is_enabled():
            return []
        hits = self.retrieval.search(query, top_k=top_k, path_prefix=path_prefix)
        return [h.to_dict() for h in hits]

# @link:block FnModulesKnowledgeServiceSearchText_76a096 = Structure
    def search_text(self, query: str, top_k: Optional[int] = None, path_prefix: str = "") -> str:
        """渲染为可引用文本（空结果返回空串）。"""
        if not is_enabled():
            return ""
        hits = self.retrieval.search(query, top_k=top_k, path_prefix=path_prefix)
        return self.retrieval.format(hits)

# @link:block FnModulesKnowledgeServiceShouldRetrieve_560147 = Structure
    def should_retrieve(self, query: str) -> bool:
        return should_retrieve(query)

# @link:block FnModulesKnowledgeServiceListDocs_c1f828 = Structure
    def list_docs(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        return [d.to_dict() for d in self.store.list_documents(limit=limit, offset=offset)]

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

# @link:block FnModulesKnowledgeServiceIngest_dd45c0 = Structure
    def ingest(self, path: str = "") -> Dict[str, Any]:
        """摄取文件/目录；path 为空时按白名单全量增量摄取。"""
        if not is_enabled():
            return {"error": "知识库已关闭（KNOWLEDGE_ENABLED=false）"}
        result = self.ingestor.ingest_path(path) if path else self.ingestor.ingest_roots()
        return result.to_dict()

# @link:block FnModulesKnowledgeServiceDelete_bef33d = Structure
    def delete(self, doc_id: str) -> Dict[str, Any]:
        if not is_enabled():
            return {"error": "知识库已关闭（KNOWLEDGE_ENABLED=false）"}
        return self.store.delete_document(doc_id)

# @link:block FnModulesKnowledgeServiceReindex_940212 = Structure
    def reindex(self, full: bool = False) -> Dict[str, Any]:
        if not is_enabled():
            return {"error": "知识库已关闭（KNOWLEDGE_ENABLED=false）"}
        return self.ingestor.reindex(full=full)

# @link:block FnModulesKnowledgeServiceStats_8a972d = Structure
    def stats(self) -> Dict[str, Any]:
        data = self.store.stats()
        data["roots"] = [str(p) for p in self.ingestor.roots()]
        data["auto_inject"] = bool(getattr(settings, "KNOWLEDGE_AUTO_INJECT", True))
        return data


_service: Optional[KnowledgeService] = None


# @link:block FnModulesKnowledgeServiceGetKnowledgeService_2b5ee2 = Structure
def get_knowledge_service() -> KnowledgeService:
    """端口优先取知识库服务：接管 ``knowledge_base`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_knowledge_service`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("knowledge_base")
    if factory is None:
        return _default_knowledge_service()
    return factory()


# @link:block FnModulesKnowledgeServiceDefaultKnowledgeService_03d05a = Structure
def _default_knowledge_service() -> KnowledgeService:
    global _service
    if _service is None:
        _service = KnowledgeService()
    return _service


# @link:block FnModulesKnowledgeServiceResetKnowledgeService_5b6fd8 = Structure
def reset_knowledge_service() -> None:
    """释放门面缓存（测试 / 配置变更用）。"""
    global _service
    _service = None


__all__ = ["KnowledgeService", "get_knowledge_service", "reset_knowledge_service"]
