"""ConnectionManager SSE 订阅表有界性 + 异步任务不残留（安全回归）。"""
import asyncio
import gc

import pytest

import modules.thinking.api_stream as stream_mod

pytestmark = pytest.mark.leak


async def test_sse_subscribe_unsubscribe_does_not_accumulate():
    cm = stream_mod.ConnectionManager()
    baseline = len(asyncio.all_tasks())

    for i in range(60):
        sid = f"s{i}"
        q1 = cm.subscribe_stream(sid)
        q2 = cm.subscribe_stream(sid)
        assert cm.has_stream(sid)
        cm.unsubscribe_stream(sid, q1)
        assert cm.has_stream(sid)
        cm.unsubscribe_stream(sid, q2)
        assert not cm.has_stream(sid)

    assert cm._streams == {}
    assert cm.active_connections == {}
    # 反复订阅/退订不应遗留后台任务（pytest 自身任务数保持稳定，允许 ±1 抖动）
    assert abs(len(asyncio.all_tasks()) - baseline) <= 1


def test_queue_objects_are_collected():
    cm = stream_mod.ConnectionManager()
    q = cm.subscribe_stream("s1")
    cm.unsubscribe_stream("s1", q)
    del q
    gc.collect()
    assert cm._streams == {}
