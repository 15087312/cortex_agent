"""两个独立解释器竞争同一 SQLite 文件，无需模型或真实用户目录。"""

import json
import subprocess
import sys

from modules.memory.threshold_extract import TurnExtractQueue


def enqueue(q, owner, key):
    q.enqueue(
        owner,
        key,
        {
            "session_id": "one",
            "user_text": "x",
            "assistant_text": "y",
            "user_msg_id": "u",
            "assistant_msg_id": key,
        },
    )


def test_only_one_owner_claim_across_processes_and_recover_dead_pid(tmp_path):
    db = tmp_path / "runtime.db"
    q = TurnExtractQueue(str(db))
    enqueue(q, "a", "1")
    enqueue(q, "a", "2")
    enqueue(q, "b", "1")
    code = """
from modules.memory.threshold_extract import TurnExtractQueue
import sys, json
row = TurnExtractQueue(sys.argv[1]).claim_next('a')
print(json.dumps(row), flush=True)
sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, str(db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            row = json.loads(child.stdout.readline())
            assert row["turn_key"] == "1"
            assert q.claim_next("a") is None
            assert q.claim_next("b")["turn_key"] == "1"
        finally:
            child.kill()
            child.wait(timeout=10)
    recovered = q.claim_next("a")
    assert recovered["turn_key"] == "1"
    assert recovered["fence"] > row["fence"]
    assert q.mark_completed("a", "1", fence=recovered["fence"])
    assert q.claim_next("a")["turn_key"] == "2"


def test_expired_owner_cannot_renew_write_or_complete(tmp_path):
    import pytest

    from modules.memory.threshold_extract import TurnLeaseLost

    now = 100.0
    db = str(tmp_path / "leases.db")
    old_queue = TurnExtractQueue(db, lease_seconds=9, clock=lambda: now)
    new_queue = TurnExtractQueue(db, lease_seconds=9, clock=lambda: now)
    enqueue(old_queue, "a", "first")
    enqueue(old_queue, "a", "second")
    old = old_queue.claim_next("a")
    now = 108
    assert old_queue.renew("a", old["fence"])
    now = 110
    assert new_queue.claim_next("a") is None
    now = 118
    new = new_queue.claim_next("a")
    assert new["turn_key"] == "first" and new["fence"] > old["fence"]
    assert not old_queue.renew("a", old["fence"])
    assert not old_queue.mark_failed("a", "first", fence=old["fence"])
    assert not old_queue.mark_completed("a", "first", fence=old["fence"])
    with pytest.raises(TurnLeaseLost), old_queue.guard_writes("a", old["fence"]):
        pytest.fail("stale worker entered persistence")
    with new_queue.guard_writes("a", new["fence"]):
        pass
    assert new_queue.mark_completed("a", "first", fence=new["fence"])
    assert new_queue.claim_next("a")["turn_key"] == "second"


async def test_reducer_cannot_persist_after_lease_loss(tmp_path, monkeypatch):
    import pytest

    from modules.memory.event_reducer import EventReducer
    from modules.memory.threshold_extract import TurnLeaseLost, _turn_write_guard

    now = 100
    queue = TurnExtractQueue(
        str(tmp_path / "runtime.db"), lease_seconds=2, clock=lambda: now
    )
    enqueue(queue, "a", "first")
    old = queue.claim_next("a")
    reducer = EventReducer()
    recorded = []
    monkeypatch.setattr(
        reducer, "_persist_reduction", lambda *args: recorded.append(args)
    )

    async def delayed_result(*args, **kwargs):
        nonlocal now
        now = 103
        new = queue.claim_next("a")
        assert new["fence"] > old["fence"]
        return {"causal_nodes": [{"label": "old write"}]}

    monkeypatch.setattr(reducer, "_call_llm", delayed_result)
    token = _turn_write_guard.set(lambda: queue.guard_writes("a", old["fence"]))
    try:
        with pytest.raises(TurnLeaseLost):
            await reducer.reduce(
                "test",
                "user source",
                "a",
                existing_nodes=[],
                source_refs=[{"message_id": "m"}],
            )
    finally:
        _turn_write_guard.reset(token)
    assert not recorded


def test_retries_keep_owner_order_and_stop_after_attempt_limit(tmp_path):
    now = 100
    queue = TurnExtractQueue(str(tmp_path / "runtime.db"), clock=lambda: now)
    enqueue(queue, "a", "first")
    enqueue(queue, "a", "second")
    for delay in (30, 60, 90):
        claimed = queue.claim_next("a")
        assert claimed["turn_key"] == "first"
        assert queue.mark_failed("a", "first", fence=claimed["fence"])
        assert queue.claim_next("a") is None
        assert queue.requeue_transient_failures() == 0
        now += delay
        expected = delay < 90
        assert queue.requeue_transient_failures() == int(expected)
    assert queue.claim_next("a") is None
    assert queue.requeue_failed("a") == 1
    reentered = queue.claim_next("a")
    assert queue.mark_completed("a", "first", fence=reentered["fence"])
    assert queue.claim_next("a")["turn_key"] == "second"


def test_live_old_process_cannot_persist_after_takeover(tmp_path):
    db = tmp_path / "runtime.db"
    q = TurnExtractQueue(str(db), clock=lambda: 200)
    enqueue(q, "a", "first")
    code = """
from pathlib import Path
import json, sys
from modules.memory.threshold_extract import TurnExtractQueue, TurnLeaseLost
q = TurnExtractQueue(sys.argv[1], clock=lambda: 100)
claim = q.claim_next("a")
print(claim["fence"], flush=True)
sys.stdin.readline()
persisted = False
try:
    with q.guard_writes("a", claim["fence"]):
        Path(sys.argv[2]).write_text("stale")
        persisted = True
except TurnLeaseLost:
    pass
print(json.dumps([persisted, q.mark_completed("a", "first", fence=claim["fence"])]), flush=True)
"""
    stale_file = tmp_path / "stale"
    with subprocess.Popen(
        [sys.executable, "-c", code, str(db), str(stale_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            first_version = int(child.stdout.readline())
            recovered = q.claim_next("a")
            assert recovered["turn_key"] == "first"
            assert recovered["fence"] > first_version
            child.stdin.write("write\n")
            child.stdin.flush()
            assert json.loads(child.stdout.readline()) == [False, False]
            assert child.wait(timeout=10) == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    assert not stale_file.exists()
    assert q.mark_completed("a", "first", fence=recovered["fence"])
