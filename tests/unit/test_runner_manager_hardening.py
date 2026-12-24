"""证伪式回归测试：验证 ModelRunnerManager 启动原子性、前缀碰撞、失败回滚与监听退避。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from modules.thinking.core.runner_manager import ModelRunnerManager


def _patch_manager_deps(monkeypatch, *, identities=None, max_per_role=1, start_coro=None):
    ident_map = identities or {
        "code": {"tier": "expert", "model_id": "code", "role": "code", "name": "代码专家"},
        "code_reviewer": {
            "tier": "expert",
            "model_id": "code_reviewer",
            "role": "code_reviewer",
            "name": "代码审查",
        },
    }

    import modules.thinking.identity as ident_mod
    import modules.thinking.model_factory as mf_mod
    import modules.thinking.core.model_runner as mr_mod
    from config.settings import settings

    monkeypatch.setattr(ident_mod, "get_identities", lambda: ident_map)
    monkeypatch.setattr(
        ident_mod.ModelIdentity,
        "from_template",
        classmethod(
            lambda cls, key: SimpleNamespace(
                model_id=ident_map[key].get("model_id", key),
                tier=ident_map[key].get("tier", "expert"),
                role=ident_map[key].get("role", key),
                name=ident_map[key].get("name", key),
                default_skill="",
            )
        ),
    )
    monkeypatch.setattr(
        ident_mod,
        "get_permissions",
        lambda key: SimpleNamespace(max_concurrent_runners=max_per_role),
    )
    monkeypatch.setattr(type(settings), "get_agent_active", lambda self, key: True)
    monkeypatch.setattr(type(settings), "get_forced_skill", lambda self: "")

    class _FakeFactory:
        def create_large(self, identity):
            return SimpleNamespace(identity=identity, client=MagicMock())

        def create_supervisor(self, identity):
            return SimpleNamespace(identity=identity, client=MagicMock())

        def create_expert(self, identity):
            return SimpleNamespace(identity=identity, client=MagicMock())

        def destroy(self, model_id):
            return None

    monkeypatch.setattr(mf_mod, "get_model_factory", lambda: _FakeFactory())

    class _FakeRunner:
        MAX_CHAT_TOOL_TURNS = 10

        def __init__(self, model_instance, session_id="", manager=None, blackboard=None, turn_context=None):
            self.instance = model_instance
            self.identity = model_instance.identity
            self.model_id = self.identity.model_id
            self.tier = self.identity.tier
            self.session_id = session_id
            self.manager = manager
            self.blackboard = blackboard
            self.workdir = ""
            self._running = False
            self._status = "idle"
            self._status_detail = ""
            self._react_loop = None
            self._think_loop_state = None
            self._thinker = None
            self._task_description = ""
            self._started_at = 0.0
            self.supervisor = ""
            self.context_tokens = 0
            self.context_window_size = 128000
            self._active_skill = None
            self._active_skill_tool_rules = None

        async def start(self, task_description, **kwargs):
            if start_coro is not None:
                await start_coro(self, task_description, **kwargs)
            else:
                await asyncio.sleep(0)
            self._running = True

        async def stop(self):
            self._running = False

    monkeypatch.setattr(mr_mod, "ModelRunner", _FakeRunner)


@pytest.mark.asyncio
async def test_prefix_collision_does_not_block_shorter_base_role(monkeypatch):
    """_runners 中已有 code_reviewer_001 时启动 code（max_per_role=1），应成功拿到 code_001。"""
    _patch_manager_deps(monkeypatch, max_per_role=1)
    mgr = ModelRunnerManager(session_id="sess_prefix")
    mgr._runners["code_reviewer_001"] = MagicMock(tier="expert")
    mgr._count_by_tier["expert"] = 1

    model_id = await mgr.start_runner("code", "写一段函数")
    assert model_id == "code_001"
    assert "code_001" in mgr._runners
    assert "code_reviewer_001" in mgr._runners
    assert mgr._count_by_tier["expert"] == 2


@pytest.mark.asyncio
async def test_concurrent_start_runner_respects_max_per_role(monkeypatch):
    """并发 gather 两个 start_runner（max_per_role=1）时，至多 1 个成功，不得覆盖或突破上限。"""
    async def _slow_start(runner, task_desc, **kwargs):
        await asyncio.sleep(0.05)

    _patch_manager_deps(monkeypatch, max_per_role=1, start_coro=_slow_start)
    mgr = ModelRunnerManager(session_id="sess_race")

    res1, res2 = await asyncio.gather(
        mgr.start_runner("code", "任务一", probe_id="p1"),
        mgr.start_runner("code", "任务二", probe_id="p2"),
    )
    succeeded = [r for r in (res1, res2) if r is not None]
    assert len(succeeded) == 1
    assert succeeded[0] == "code_001"
    assert len(mgr._runners) == 1
    assert mgr._count_by_tier["expert"] == 1


@pytest.mark.asyncio
async def test_start_runner_failure_rolls_back_state_cleanly(monkeypatch):
    """runner.start() 抛 RuntimeError('boom') 时，返回 None 且三处注册状态全部回滚。"""
    async def _boom_start(runner, task_desc, **kwargs):
        raise RuntimeError("boom")

    _patch_manager_deps(monkeypatch, max_per_role=1, start_coro=_boom_start)
    mgr = ModelRunnerManager(session_id="sess_rollback")

    res = await mgr.start_runner("code", "会失败的任务", probe_id="probe_boom")
    assert res is None
    assert mgr._runners == {}
    assert mgr._probe_map == {}
    assert mgr._count_by_tier["expert"] == 0


@pytest.mark.asyncio
async def test_listen_loop_exponential_backoff_and_immediate_cancel(monkeypatch):
    """_drain_runner_messages() 持续抛错时，0.25s 内异常次数 <= 4，且可被 CancelledError 立即打断。"""
    mgr = ModelRunnerManager(session_id="sess_backoff")
    mgr._running = True
    error_count = 0

    async def _failing_drain():
        nonlocal error_count
        error_count += 1
        mgr._message_event.set()
        raise RuntimeError("bus broken")

    monkeypatch.setattr(mgr, "_drain_runner_messages", _failing_drain)
    mgr._message_event.set()

    task = asyncio.create_task(mgr._listen_loop())
    await asyncio.sleep(0.25)

    assert 1 <= error_count <= 4

    t0 = asyncio.get_running_loop().time()
    task.cancel()
    await asyncio.wait_for(task, timeout=0.5)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 0.2
