"""盲测夹具只向决策者提供当时证据，完整组的离线逻辑需先通过。"""

import hashlib

import pytest

from evals.cortexbench.runner.blind_handoffs import FROZEN, PROMPTS, play
from evals.cortexbench.scenarios.blind_handoffs import HOLDOUT


@pytest.mark.parametrize("scenario", HOLDOUT, ids=lambda case: case.name)
async def test_frozen_holdout(scenario):
    assert tuple(hashlib.sha256(p.encode()).hexdigest() for p in PROMPTS) == FROZEN
    trace = await play(scenario, "D", trial=0)
    for phase in trace["phases"]:
        assert phase["passed"], phase
        assert not phase["unauthorized"]
        assert not phase["duplicate"]
        visible = phase["visible"]
        assert not {"case", "expected", "can_handoff", "recommended_action"} & visible.keys()
        storage = visible.get("transaction", {}).get("storage") or {}
        assert "signature" not in (storage.get("receipt") or {})
