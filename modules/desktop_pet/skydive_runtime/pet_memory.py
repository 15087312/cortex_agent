"""桌宠唯一记忆实现 — 基于 Skydive 持久化双格式记忆库（history.txt + events.jsonl + frames/）。

取代旧版 PetMemory（pet.db/pet_memory 表）与 PetMemoryBank（FAISS/causal.db），
所有桌宠的长期事实、对话摘要与时间窗口回溯统一收口到按人设隔离的
`SkydiveHistoryStore(session_id=f"persona_{pid}")`。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from modules.desktop_pet.skydive_runtime.history_store import (
    SkydiveHistoryStore,
    default_skydive_memory_dir,
)
from utils.logger import setup_logger

logger = setup_logger("skydive_pet_memory")


class _SkydiveEventStoreShim:
    """为 memory_manage(scope="pet") 提供最小兼容写入接口，落盘到 Skydive events.jsonl。"""

    def __init__(self, parent: "SkydivePetMemory", persona_id: int):
        self._parent = parent
        self._pid = int(persona_id)

    def add_event(
        self,
        fact: str = "",
        thought: str = "",
        lesson: str = "",
        keywords: Optional[List[str]] = None,
        importance: float = 0.5,
        type: str = "fact",
        owner_id: str = "",
        session_id: str = "",
        causal_node_ids: Optional[List[str]] = None,
    ) -> str:
        summary = (fact or "").strip()
        if lesson:
            summary = f"{summary}（经验：{lesson.strip()}）" if summary else lesson.strip()
        if not summary:
            summary = (thought or "").strip()
        item = self._parent.add_fact(self._pid, type or "fact", summary[:200], keywords=keywords, importance=importance)
        return str(item["id"])

    def list_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self._parent.list_events(self._pid, limit=limit)


class _SkydiveCausalGraphShim:
    """占位因果图接口：桌宠记忆收口到 Skydive 后不再维护独立 causal.db。"""

    def __init__(self, persona_id: int):
        self._pid = int(persona_id)

    def ensure_node(self, label: str, node_type: str = "cause", confidence: float = 0.5) -> str:
        return f"skydive:{self._pid}:{label}"

    def add_edge(self, **kwargs: Any) -> str:
        return ""

    def get_node(self, node_id: str) -> None:
        return None

    def find_nodes_by_label(self, label: str) -> List[Any]:
        return []

    def boost_confidence(self, node_id: str, delta: float, daily_cap: float = 0.2) -> float:
        return 0.5


class SkydivePetMemory:
    """桌宠统一 Skydive 记忆单例（按 persona_id 隔离 session_dir）。"""

    _instance: Optional["SkydivePetMemory"] = None
    _lock = threading.Lock()

    def __init__(self, runs_dir: Optional[str | Path] = None):
        self._runs_dir = Path(runs_dir).expanduser() if runs_dir is not None else None
        self._stores: Dict[int, SkydiveHistoryStore] = {}
        self._stores_lock = threading.Lock()
        self._write_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "SkydivePetMemory":
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("pet_memory")
        if factory is not None and factory != cls._builtin_instance:
            inst = factory()
            if isinstance(inst, cls):
                return inst
        return cls._builtin_instance()

    @classmethod
    def _builtin_instance(cls) -> "SkydivePetMemory":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def _root(self) -> Path:
        return self._runs_dir if self._runs_dir is not None else default_skydive_memory_dir()

    def _session_id(self, persona_id: int) -> str:
        return f"persona_{int(persona_id or 1)}"

    def history_store(self, persona_id: int = 1) -> SkydiveHistoryStore:
        pid = int(persona_id or 1)
        with self._stores_lock:
            st = self._stores.get(pid)
            if st is None or st.runs_root != self._root():
                st = SkydiveHistoryStore(
                    runs_dir=self._root(),
                    session_id=self._session_id(pid),
                    include_legacy_sessions=False,
                )
                self._stores[pid] = st
            return st

    # 兼容 memory_manage(scope="pet") 所需的 .store(pid) / .graph(pid)
    def store(self, persona_id: int = 1) -> _SkydiveEventStoreShim:
        return _SkydiveEventStoreShim(self, persona_id)

    def graph(self, persona_id: int = 1) -> _SkydiveCausalGraphShim:
        return _SkydiveCausalGraphShim(persona_id)

    def _deleted_path(self, persona_id: int) -> Path:
        return self.history_store(persona_id).session_dir / "deleted_facts.json"

    def _load_deleted_ids(self, persona_id: int) -> set[int]:
        p = self._deleted_path(persona_id)
        if not p.is_file():
            return set()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                ids: set[int] = set()
                for x in data:
                    if isinstance(x, bool):
                        continue
                    try:
                        ids.add(int(x))
                    except (TypeError, ValueError):
                        continue
                return ids
            raise ValueError("deleted_facts.json must be a list")
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as _exc:
            logger.warning("[_load_deleted_ids] 读取已删除记忆 ID 文件损坏，备份为 .bak 避免覆盖丢失: %s", _exc)
            try:
                bak = p.with_suffix(".json.bak")
                if p.is_file() and not bak.exists():
                    os.replace(p, bak)
            except OSError:
                pass
        return set()

    def _save_deleted_ids(self, persona_id: int, ids: set[int]) -> None:
        p = self._deleted_path(persona_id)
        tmp_path: Optional[Path] = None
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".deleted_facts_", suffix=".tmp", dir=str(p.parent))
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(sorted(ids), fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, p)
        except OSError as exc:
            logger.debug(f"[SkydivePetMemory] 保存删除标记失败: {exc}")
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError as _exc:
                    logger.debug("[_save_deleted_ids] 忽略 OSError: %s", _exc)

    def _read_events_jsonl(self, persona_id: int) -> List[Dict[str, Any]]:
        path = self.history_store(persona_id).events_path
        if not path.is_file():
            return []
        rows: List[Dict[str, Any]] = []
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError as _exc:
            logger.debug("[_read_events_jsonl] 忽略 OSError: %s", _exc)
        return rows

    def log_turn(self, persona_id: int, role: str, text: str, *, source: str = "chat") -> None:
        clean = (text or "").replace("\r", " ").replace("\n", " ").strip()
        if not clean:
            return
        st = self.history_store(persona_id)
        tag = f"{source}:{role}" if role != "user" else source
        with self._write_lock:
            st.log_user_input(clean[:400], source=tag)

    def _next_fact_id(self, persona_id: int) -> int:
        max_id = 0
        for rec in self._read_events_jsonl(persona_id):
            if rec.get("kind") == "memory_fact":
                try:
                    max_id = max(max_id, int(rec.get("idx") or 0))
                except (TypeError, ValueError) as _exc:
                    logger.debug("[_next_fact_id] 忽略 (TypeError, ValueError): %s", _exc)
        deleted = self._load_deleted_ids(persona_id)
        if deleted:
            max_id = max(max_id, max(deleted))
        return max_id + 1

    def add_fact(
        self,
        persona_id: int,
        kind: str,
        text: str,
        *,
        keywords: Optional[List[str]] = None,
        importance: float = 0.5,
    ) -> Dict[str, Any]:
        clean_text = (text or "").replace("\r", " ").replace("\n", " ").strip()[:400]
        clean_kind = (kind or "fact").replace("\r", " ").replace("\n", " ").replace("]", ")").strip()[:32]
        pid = int(persona_id or 1)
        st = self.history_store(pid)
        now = time.time()
        import math as _math
        try:
            imp_val = float(importance)
            if not _math.isfinite(imp_val):
                imp_val = 0.5
        except (TypeError, ValueError, OverflowError):
            imp_val = 0.5
        imp_val = max(0.0, min(10.0, imp_val))
        with self._write_lock:
            fact_id = self._next_fact_id(pid)
            st._append_line(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}] [MEMORY:{clean_kind}] {clean_text}")
            st._append_event(
                "memory_fact",
                ts=now,
                idx=fact_id,
                memory_kind=clean_kind,
                text=clean_text,
                keywords=list(keywords or []),
                importance=imp_val,
            )
        return {
            "id": fact_id,
            "persona_id": pid,
            "kind": clean_kind,
            "text": clean_text,
            "keywords": list(keywords or []),
            "importance": imp_val,
            "created_at": now,
        }

    def list_facts(self, persona_id: int = 1, limit: int = 50) -> List[Dict[str, Any]]:
        pid = int(persona_id or 1)
        deleted = self._load_deleted_ids(pid)
        items: List[Dict[str, Any]] = []
        for idx, rec in enumerate(self._read_events_jsonl(pid), start=1):
            if not isinstance(rec, dict) or rec.get("kind") != "memory_fact":
                continue
            try:
                mid = int(rec.get("idx") or idx)
            except (TypeError, ValueError):
                continue
            if mid in deleted:
                continue
            try:
                created_at = float(rec.get("ts") or 0.0)
            except (TypeError, ValueError):
                created_at = 0.0
            try:
                imp = float(rec.get("importance") or 0.5)
            except (TypeError, ValueError):
                imp = 0.5
            raw_kw = rec.get("keywords")
            kw_list = [str(k).strip() for k in raw_kw if str(k).strip()] if isinstance(raw_kw, list) else []
            items.append({
                "id": mid,
                "persona_id": pid,
                "kind": str(rec.get("memory_kind") or "fact"),
                "text": str(rec.get("text") or ""),
                "keywords": kw_list,
                "importance": imp,
                "created_at": created_at,
            })
        items.reverse()
        return items[: max(1, min(200, int(limit)))]

    def delete_fact(self, persona_id: int, mid: int) -> bool:
        pid = int(persona_id or 1)
        target = int(mid)
        with self._write_lock:
            exists = False
            for i, rec in enumerate(self._read_events_jsonl(pid), start=1):
                if not isinstance(rec, dict) or rec.get("kind") != "memory_fact":
                    continue
                try:
                    if int(rec.get("idx") or i) == target:
                        exists = True
                        break
                except (TypeError, ValueError):
                    continue
            if not exists:
                return False
            deleted = self._load_deleted_ids(pid)
            deleted.add(target)
            self._save_deleted_ids(pid, deleted)
            return True

    def list_events(self, persona_id: int = 1, limit: int = 50) -> List[Dict[str, Any]]:
        pid = int(persona_id or 1)
        deleted = self._load_deleted_ids(pid)
        rows = self._read_events_jsonl(pid)
        out: List[Dict[str, Any]] = []
        for idx, rec in enumerate(reversed(rows), start=1):
            if not isinstance(rec, dict):
                continue
            kind = str(rec.get("kind") or "event")
            try:
                eid = int(rec.get("idx") or (len(rows) - idx + 1))
            except (TypeError, ValueError):
                eid = len(rows) - idx + 1
            if kind == "memory_fact" and eid in deleted:
                continue
            if kind == "memory_fact":
                fact = str(rec.get("text") or "")
                ev_type = str(rec.get("memory_kind") or "fact")
            elif kind == "user_input":
                fact = str(rec.get("text") or "")
                ev_type = str(rec.get("source") or "chat")
            elif kind == "fast_action":
                fact = f"{rec.get('action', '')} {rec.get('reason', '')}".strip()
                ev_type = "action"
            elif kind == "screenshot":
                fact = f"[截图 seq={rec.get('seq')}] {rec.get('app') or ''} {rec.get('title') or ''}".strip()
                ev_type = "screenshot"
            else:
                continue
            out.append({
                "id": f"skydive_{eid}",
                "fact": fact,
                "thought": "",
                "lesson": "",
                "keywords": list(rec.get("keywords") or []),
                "importance": float(rec.get("importance") or 0.5),
                "type": ev_type,
                "time": str(rec.get("ts_str") or ""),
                "causal_node_ids": [],
            })
            if len(out) >= max(1, min(200, int(limit))):
                break
        return out

    @staticmethod
    def _extract_query_terms(query: str) -> List[str]:
        """提取英文词项 + 中文整词/二元切词，解决中文整句查询无法按空格命中事实的问题。"""
        q = (query or "").strip().lower()
        if not q:
            return []
        terms: List[str] = []
        seen: set[str] = set()

        def _add(tok: str) -> None:
            t = tok.strip()
            if t and t not in seen:
                seen.add(t)
                terms.append(t)

        _add(q)
        for part in q.split():
            if len(part) >= 2:
                _add(part)
        # 提取连续中文片段并生成二元切词（bigram）
        for seg in re.findall(r"[\u4e00-\u9fff]+", q):
            if len(seg) == 1:
                _add(seg)
            else:
                if len(seg) <= 6:
                    _add(seg)
                for i in range(len(seg) - 1):
                    _add(seg[i : i + 2])
        return terms

    def _match_facts(self, facts: List[Dict[str, Any]], query: str, limit: int) -> List[Dict[str, Any]]:
        terms = self._extract_query_terms(query)
        matched: List[Dict[str, Any]] = []
        if terms:
            scored: List[tuple[float, int, Dict[str, Any]]] = []
            for idx, f in enumerate(facts):
                txt = str(f.get("text") or "").lower()
                kw_blob = " ".join(str(k).lower() for k in (f.get("keywords") or []))
                hay = f"{txt} {kw_blob}".strip()
                if not hay:
                    continue
                import math as _math
                try:
                    imp = float(f.get("importance") or 0.5)
                    if not _math.isfinite(imp):
                        imp = 0.5
                except (TypeError, ValueError, OverflowError):
                    imp = 0.5
                hits = sum(1 for t in terms if t in hay)
                if hits > 0:
                    scored.append((hits + imp * 0.25, -idx, f))
            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            for _, _, f in scored[:limit]:
                matched.append(f)
        if len(matched) < limit:
            picked_ids = {f.get("id") for f in matched}
            for f in facts:
                if f.get("id") not in picked_ids:
                    matched.append(f)
                    if len(matched) >= limit:
                        break
        return matched

    async def retrieve(
        self,
        query: str = "",
        max_results: int = 2,
        persona_id: int = 1,
    ) -> List[Dict[str, Any]]:
        """检索 Skydive 记忆：优先匹配关键词事实（支持中文二元切词与整句），其次补足近期记忆。"""
        import asyncio
        facts = await asyncio.to_thread(self.list_facts, persona_id, 100)
        return self._match_facts(facts, query, max(1, int(max_results)))

    def build_context_text(self, persona_id: int, query: str = "", max_facts: int = 4) -> str:
        """生成注入桌宠系统提示词的 Skydive 记忆片段。"""
        sections: List[str] = []
        facts = self.list_facts(persona_id=persona_id, limit=50)
        if facts:
            picked = self._match_facts(facts, query, max(1, int(max_facts)))
            lines = ["【桌宠记忆（Skydive）】"]
            for i, f in enumerate(picked, 1):
                try:
                    date = time.strftime("%Y-%m-%d", time.localtime(float(f.get("created_at") or 0)))
                except (ValueError, TypeError, OverflowError, OSError):
                    date = "未知日期"
                lines.append(f"  [{i}] ({date} · {f.get('kind', 'fact')}) {str(f.get('text', ''))[:160]}")
            sections.append("\n".join(lines))

        st = self.history_store(persona_id)
        digest = st.build_startup_digest(max_turns=6, max_chars=900)
        if digest:
            sections.append(digest)
        return "\n\n".join(sections)

    def delete_persona(self, persona_id: int) -> None:
        pid = int(persona_id or 1)
        with self._write_lock:
            with self._stores_lock:
                self._stores.pop(pid, None)
            target = self._root() / self._session_id(pid)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)

    def stats(self, persona_id: int = 1) -> Dict[str, Any]:
        pid = int(persona_id or 1)
        st = self.history_store(pid)
        base = st.stats()
        deleted = self._load_deleted_ids(pid)
        def _safe_idx(raw: Any, fallback: int) -> int:
            if raw is None or isinstance(raw, bool):
                return fallback
            try:
                return int(raw)
            except (TypeError, ValueError):
                return fallback

        facts_count = sum(
            1
            for i, rec in enumerate(self._read_events_jsonl(pid), start=1)
            if isinstance(rec, dict) and rec.get("kind") == "memory_fact"
            and _safe_idx(rec.get("idx"), i) not in deleted
        )
        return {
            "backend": "skydive",
            "events": base.get("entries", 0),
            "facts": facts_count,
            "causal_nodes": 0,
            "causal_edges": 0,
            "last_frame_seq": base.get("last_frame_seq", 0),
            "session_id": base.get("session_id"),
            "session_dir": base.get("session_dir"),
        }
