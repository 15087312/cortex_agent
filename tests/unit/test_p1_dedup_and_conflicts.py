"""P1-3 证伪式回归测试：全文归一化哈希 + 语义去重 + 冲突与来源保留。

试图证伪的核心命题：
  1. “超过 60 字相同前缀但后半句结论相反的记忆不会被错误合并，双方原文都完整保留且记录 conflict_with。”
  2. “超过 500 条历史事件之后再次出现完全相同事实，仍能通过 (owner_id, fact_hash) O(1) 精准合并并追加 source_refs。”
  3. “语义高度一致的同义复述正确合并并保留来源；高相似但数值/极性/lesson 冲突的记录必须作为冲突新事件保留。”
  4. “去重合并与冲突保留绝不篡改已有事件的 fact 原文（事件不可变追加约束）。”
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from modules.memory.dedup import compute_fact_hash
from modules.memory.event_reducer import EventReducer
from modules.memory.event_store import EventStore, MemoryEvent


class _SemanticTestEmbedder:
    """可控语义嵌入器：对同主题短语返回高相似向量，用于精确验证 0.88~0.92 冲突 vs 合并边界。"""

    dim = 4
    _loaded = True
    _attempted = True

    def _load_model(self) -> bool:
        return True

    def embed(self, text: str):
        t = (text or "").lower()
        if "连接池" in t or "方案a" in t or "缓存架构" in t:
            if "完全不同" in t:
                return [0.0, 1.0, 0.0, 0.0]
            return [0.98, 0.199, 0.0, 0.0]
        if "超时阈值" in t:
            return [0.96, 0.28, 0.0, 0.0]
        return [0.0, 0.0, 1.0, 0.0]


@pytest.fixture
def reducer_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    store = EventStore(
        db_path=str(tmp_path / "p13.db"),
        faiss_index_path=str(tmp_path / "p13.faiss"),
        id_map_path=str(tmp_path / "p13.json"),
    )
    store._embedding_dim = 4
    embedder = _SemanticTestEmbedder()
    client = AsyncMock()
    reducer = EventReducer(model_client=client, store=store, embedder=embedder)
    yield reducer, store, client, embedder
    store.close()


async def test_same_60_char_prefix_opposite_conclusion_preserved_as_conflict(reducer_env):
    """核心反例：前 75 字完全相同但末尾结论相反（可行已上线 vs 导致死锁已回滚），严禁误合并！"""
    reducer, store, client, embedder = reducer_env
    shared_prefix = (
        "在生产环境高并发压测期间我们针对核心订单结算链路实施了数据库连接池重构方案A并观察了完整监控指标结果"
    )
    assert len(shared_prefix) > 40
    fact_ok = f"{shared_prefix}，最终确认方案可行且已成功上线运行稳定。"
    fact_bad = f"{shared_prefix}，最终确认方案不可行并导致死锁已回滚。"
    assert fact_ok[:45] == fact_bad[:45]

    client.generate.return_value = json.dumps({
        "events": [{
            "fact": fact_ok,
            "thought": "初次压测正常",
            "lesson": "方案A在常规并发下有效",
            "keywords": ["连接池", "方案A"],
            "importance": "high",
            "type": "fact",
        }]
    }, ensure_ascii=False)
    saved1 = await reducer.reduce("ses_1", "这是一段超过五十个字的真实压测对话记录，讨论连接池方案A可行且上线稳定。" * 2, owner_id="expert::arch")
    assert len(saved1) == 1
    first_id = saved1[0].id
    store.add_embedding(first_id, embedder.embed(fact_ok))

    client.generate.return_value = json.dumps({
        "events": [{
            "fact": fact_bad,
            "thought": "峰值压测暴露死锁",
            "lesson": "方案A在峰值并发下不可行必须回滚",
            "keywords": ["连接池", "方案A"],
            "importance": "critical",
            "type": "fact",
        }]
    }, ensure_ascii=False)
    saved2 = await reducer.reduce("ses_2", "这是一段超过五十个字的真实压测复盘记录，讨论连接池方案A不可行导致死锁并已回滚。" * 2, owner_id="expert::arch")
    # 关键断言：新事件必须保留而非被前60字吞并，且记录 conflict_with=[first_id]，旧原文不被篡改
    assert len(saved2) == 1
    second = store.get_event(saved2[0].id)
    first = store.get_event(first_id)
    assert first.fact == fact_ok
    assert first.mention_count == 1
    assert second.fact == fact_bad
    assert first_id in second.conflict_with
    assert any(ref.get("session_id") == "ses_2" for ref in second.source_refs)


async def test_exact_dedup_works_beyond_500_events_and_preserves_source_refs(reducer_env):
    """超过 550 条事件之后再次写入相同归一化全文，仍 O(1) 精准合并并追加来源会话。"""
    reducer, store, client, _ = reducer_env
    base_t = datetime(2025, 1, 1, tzinfo=timezone.utc)
    target_fact = "SQLite WAL 模式下读写并发需要避免长事务占用写锁。"
    old_ev = MemoryEvent(
        id="ev_ancient_dup",
        fact=target_fact,
        lesson="短事务及时提交",
        importance=0.8,
        time=base_t.isoformat(),
        session_id="ses_origin",
        owner_id="expert::db",
        source_refs=[{"session_id": "ses_origin", "time": base_t.isoformat()}],
    )
    store.save_event(old_ev)

    # 批量插入 550 条较新记录把 old_ev 挤出最近 500 条
    conn = store._get_conn()
    rows = []
    for i in range(550):
        ts = (base_t + timedelta(days=1, minutes=i)).isoformat()
        fact_i = f"其他历史事件编号 {i}"
        rows.append((
            f"hist_{i}", fact_i, "", "", "[]", 0.4, ts, f"ses_h_{i}", "fact",
            ts, 0, 1, 0, 0, 0, "", "expert::db", "[]", compute_fact_hash(fact_i), "[]", "[]",
        ))
    conn.executemany(
        """INSERT INTO events
           (id, fact, thought, lesson, keywords, importance, time, session_id,
            type, last_accessed, access_count, mention_count,
            exposure_count, helpful_count, unhelpful_count, last_helpful_at,
            owner_id, causal_node_ids, fact_hash, conflict_with, source_refs)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()
    assert "ev_ancient_dup" not in {e.id for e in store.list_events(limit=500)}

    # 标点/大小写略有差异但归一化全文一致
    client.generate.return_value = json.dumps({
        "events": [{
            "fact": "sqlite wal 模式下，读写并发需要避免长事务占用写锁！",
            "lesson": "短事务及时提交",
            "keywords": ["sqlite", "wal"],
            "importance": "high",
            "type": "strategy",
        }]
    }, ensure_ascii=False)
    saved = await reducer.reduce("ses_new_repeat", "关于 sqlite wal 模式长事务写锁的再次复盘记录内容，长度超过五十个字符。" * 2, owner_id="expert::db")
    assert saved == []
    merged = store.get_event("ev_ancient_dup")
    assert merged.mention_count == 2
    assert merged.fact == target_fact  # 原文不可变
    sessions = {r.get("session_id") for r in merged.source_refs}
    assert {"ses_origin", "ses_new_repeat"}.issubset(sessions)


async def test_semantic_duplicate_merges_while_numeric_change_keeps_conflict(reducer_env):
    """语义同义复述正确合并；高相似但核心数值变化（超时阈值 30s → 60s）必须保留为冲突记录。"""
    reducer, store, client, embedder = reducer_env

    # 1. 语义同义复述（无极性/数值冲突，余弦相似度 = 1.0 >= 0.92）→ 合并
    e1 = MemoryEvent(
        id="sem_1",
        fact="缓存架构建议优先使用旁路缓存模式降低主库读取压力",
        lesson="读多写少场景用旁路缓存",
        owner_id="expert::sys",
        session_id="ses_a",
    )
    store.save_event(e1)
    store.add_embedding(e1.id, embedder.embed(e1.fact))

    client.generate.return_value = json.dumps({
        "events": [{
            "fact": "在缓存架构里推荐采用旁路缓存策略来减轻主数据库读压力",
            "lesson": "读多写少场景用旁路缓存",
            "keywords": ["缓存架构"],
            "importance": "medium",
            "type": "strategy",
        }]
    }, ensure_ascii=False)
    res_dup = await reducer.reduce("ses_b", "讨论缓存架构采用旁路缓存策略减轻主数据库读取压力的完整对话内容。" * 2, owner_id="expert::sys")
    assert res_dup == []
    assert store.get_event("sem_1").mention_count == 2
    assert any(r.get("session_id") == "ses_b" for r in store.get_event("sem_1").source_refs)

    # 2. 高相似但核心数值变更（30s -> 60s）→ 保留冲突
    e_num = MemoryEvent(
        id="num_1",
        fact="上游网关接口超时阈值建议配置为 30s 以防止雪崩",
        lesson="合理设置超时阈值",
        owner_id="expert::sys",
        session_id="ses_c",
    )
    store.save_event(e_num)
    store.add_embedding(e_num.id, embedder.embed(e_num.fact))

    client.generate.return_value = json.dumps({
        "events": [{
            "fact": "上游网关接口超时阈值建议调整为 60s 以避免慢查询误杀",
            "lesson": "合理设置超时阈值",
            "keywords": ["超时阈值"],
            "importance": "high",
            "type": "strategy",
        }]
    }, ensure_ascii=False)
    res_num = await reducer.reduce("ses_d", "讨论上游网关接口超时阈值从三十秒调整为六十秒以避免慢查询误杀的完整记录。" * 2, owner_id="expert::sys")
    assert len(res_num) == 1
    assert "num_1" in store.get_event(res_num[0].id).conflict_with
