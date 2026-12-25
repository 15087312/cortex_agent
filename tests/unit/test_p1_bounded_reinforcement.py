"""P1-2 证伪式回归测试：有界记忆强化机制（消除 1.17 溢出与曝光自强化马太效应）。

试图证伪的核心命题：
  1. “在任意极端计数器与内容长度输入下，归一化评分严格满足 0.0 <= normalized <= 1.0。”
  2. “单纯重复检索曝光不会刷新遗忘曲线，也不能让低语义/老旧热门记忆压过真实高相关记忆。”
  3. “任务成功反馈（helpful=True）可稳定提升记忆排序，负反馈（helpful=False）可降权，
      且同一 task_id 重复上报保持幂等不双加。”
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from config.settings import settings
from modules.memory.event_retrieval import EventRetrieval, MAX_CONTENT_BONUS, SCORE_WEIGHTS
from modules.memory.event_store import EventStore, MemoryEvent


class _FixedEmbedder:
    dim = 4
    _loaded = True
    _attempted = True

    def _load_model(self) -> bool:
        return True

    def embed(self, text: str):
        return [1.0, 0.0, 0.0, 0.0]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_BACKGROUND_WORKER", False, raising=False)
    s = EventStore(
        db_path=str(tmp_path / "p12.db"),
        faiss_index_path=str(tmp_path / "p12.faiss"),
        id_map_path=str(tmp_path / "p12.json"),
    )
    s._embedding_dim = 4
    yield s
    s.close()


def test_normalized_score_strictly_bounded_under_extreme_counts():
    """反例：exposure=10^7, mention=10^7, helpful=10^7, fact=500字+lesson，归一化分仍 <= 1.0。"""
    now = datetime.now(timezone.utc)
    extreme = MemoryEvent(
        id="extreme_1",
        fact="测" * 500,
        lesson="极长经验教训",
        importance=1.0,
        type="strategy",
        time=now.isoformat(),
        last_helpful_at=now.isoformat(),
        access_count=10_000_000,
        exposure_count=10_000_000,
        mention_count=10_000_000,
        helpful_count=10_000_000,
        owner_id="large::large_primary",
    )
    ret = EventRetrieval()
    scored = ret._calculate_all_scores([(extreme, 1.0)], now)
    assert len(scored) == 1
    raw = scored[0][1]
    norm = ret.normalize_score(raw)
    assert raw <= sum(SCORE_WEIGHTS.values()) * MAX_CONTENT_BONUS + 1e-9
    assert 0.0 <= norm <= 1.0


async def test_passive_exposure_does_not_reset_recency_or_cause_matthew_effect(store):
    """连续被动曝光老旧情绪记忆 50 次，既不重置其时间新鲜度，也不能压过更相关的新记忆。"""
    old_time = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
    now_time = datetime.now(timezone.utc).isoformat()

    hot_old = MemoryEvent(
        id="hot_old",
        fact="一年前频繁被检索但未确认有帮助的旧记忆",
        type="emotion",
        importance=0.6,
        time=old_time,
        last_accessed=old_time,
        owner_id="expert::a",
    )
    fresh_relevant = MemoryEvent(
        id="fresh_rel",
        fact="今天更贴合当前问题的新记忆",
        type="fact",
        importance=0.6,
        time=now_time,
        last_accessed=now_time,
        owner_id="expert::a",
    )
    store.save_event(hot_old)
    store.save_event(fresh_relevant)
    store.add_embedding("hot_old", [0.75, 0.6614, 0.0, 0.0])
    store.add_embedding("fresh_rel", [0.85, 0.5268, 0.0, 0.0])

    # 模拟被动曝光 50 次（无任何 helpful 反馈）
    for _ in range(50):
        store.record_exposure("hot_old", cooldown_seconds=0.0)

    loaded_old = store.get_event("hot_old")
    assert loaded_old.exposure_count == 50
    # 关键不变式：纯曝光绝不刷新 last_accessed 或 last_helpful_at
    assert loaded_old.last_accessed == old_time
    assert loaded_old.last_helpful_at == ""

    ret = EventRetrieval(store=store, embedder=_FixedEmbedder())
    ranked = await ret.retrieve("任何查询", max_results=5, owner_id="expert::a")
    assert [ev.id for ev in ranked] == ["fresh_rel", "hot_old"]


def test_task_outcome_feedback_distinguishes_helpful_vs_unhelpful_and_is_idempotent(store):
    """真实任务成功反馈提升 utility 并刷新 last_helpful_at；负反馈降权；同 task_id 幂等不双加。"""
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(days=90)).isoformat()
    ev_help = MemoryEvent(id="ev_help", fact="有效策略", importance=0.6, time=old_iso, owner_id="expert::a")
    ev_bad = MemoryEvent(id="ev_bad", fact="误导策略", importance=0.6, time=old_iso, owner_id="expert::a")
    ev_exp_only = MemoryEvent(id="ev_exp", fact="仅曝光无反馈", importance=0.6, time=old_iso, owner_id="expert::a")
    for ev in (ev_help, ev_bad, ev_exp_only):
        store.save_event(ev)

    # 同一 task_id 重复上报 3 次只计 1 次
    assert store.record_outcome(["ev_help"], helpful=True, task_id="task_1") == 1
    assert store.record_outcome(["ev_help"], helpful=True, task_id="task_1") == 0
    assert store.record_outcome(["ev_help"], helpful=True, task_id="task_2") == 1
    assert store.record_outcome(["ev_help"], helpful=True, task_id="task_3") == 1

    # 负反馈
    assert store.record_outcome(["ev_bad"], helpful=False, task_id="task_1") == 1
    assert store.record_outcome(["ev_bad"], helpful=False, task_id="task_2") == 1

    # 仅曝光 100 次
    for _ in range(100):
        store.record_exposure("ev_exp", cooldown_seconds=0.0)

    e_help = store.get_event("ev_help")
    e_bad = store.get_event("ev_bad")
    e_exp = store.get_event("ev_exp")
    assert e_help.helpful_count == 3 and e_help.last_helpful_at != ""
    assert e_bad.unhelpful_count == 2 and e_bad.last_helpful_at == ""
    assert e_exp.exposure_count == 100 and e_exp.helpful_count == 0

    ret = EventRetrieval(store=store)
    scores = {ev.id: sc for ev, sc in ret._calculate_all_scores([(e_help, 0.8), (e_exp, 0.8), (e_bad, 0.8)], now)}
    # 排序必须严格为：真实有帮助 > 仅高频曝光 > 负反馈
    assert scores["ev_help"] > scores["ev_exp"] > scores["ev_bad"]
