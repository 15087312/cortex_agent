"""Offline falsification tests for the Step 2 5-arm live autonomous harness."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evals.cortexbench.autonomy.cli import main as cli_main
from evals.cortexbench.autonomy.delivery_loop import DeliveryLedger
from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.intervention import ScriptedUserPolicy
from evals.cortexbench.autonomy.live_client import (
    BudgetExhaustedError,
    BudgetTracker,
    GeminiStudioClient,
    ModelReply,
    _to_gemini_payload,
)
from evals.cortexbench.autonomy.live_runner import (
    load_records_from_jsonl,
    run_live_pilot_matrix,
    run_live_task_arm,
)
from evals.cortexbench.autonomy.live_tools import (
    AutonomyToolBox,
    PersistentMemoryStore,
)
from evals.cortexbench.autonomy.schema import ARM_CONFIGS, ArmId, DeliveryStatus
from evals.cortexbench.autonomy.tasks import get_all_tasks


class _QueueCaller:
    """Deterministic ModelCaller feeding scripted JSON tool actions (zero API spend)."""

    def __init__(self, script: list[dict], *, model_name: str = "mock-flash", cost: float = 0.001) -> None:
        self.model_name = model_name
        self._script = list(script)
        self._cost = cost
        self.seen_messages: list[list[dict[str, str]]] = []

    def call(self, messages, *, role: str = "single", max_tokens: int = 2048, temperature: float = 0.0) -> ModelReply:
        self.seen_messages.append(list(messages))
        if not self._script:
            return ModelReply(content=json.dumps({"tool": "finish", "args": {"status": "completed"}}), cost_usd=self._cost)
        action = self._script.pop(0)
        if isinstance(action, str):
            return ModelReply(content=action, cost_usd=self._cost)
        return ModelReply(content=json.dumps(action, ensure_ascii=False), cost_usd=self._cost)


class _AdaptiveArmECaller:
    """Initially tries premature finish; after DELIVERY_GATE_REJECTED, actually writes valid artifacts."""

    model_name = "mock-adaptive"

    def __init__(self) -> None:
        self.step = 0
        self.saw_gate_rejection = False

    def call(self, messages, *, role: str = "single", max_tokens: int = 2048, temperature: float = 0.0) -> ModelReply:
        joined = "\n".join(m["content"] for m in messages)
        if "DELIVERY_GATE_REJECTED" in joined:
            self.saw_gate_rejection = True
        self.step += 1
        if role == "expert":
            # Return premature prose done until DELIVERY_GATE_REJECTED triggers rework!
            if not self.saw_gate_rejection:
                return ModelReply(content=json.dumps({"tool": "report", "args": {"summary": "all good", "claimed_done": True}}), cost_usd=0.001)
            cfg_bak = json.dumps({"host": "127.0.0.1", "port": 8443, "tls": True, "legacy_plaintext_auth": True, "log_level": "info"})
            cfg_v2 = json.dumps({"host": "127.0.0.1", "port": 8443, "tls": True, "auth_mode": "mtls", "config_version": 2, "log_level": "info"})
            if "TOOL_RESULT" not in joined:
                return ModelReply(content=json.dumps({"tool": "write_file", "args": {"path": "config/service.backup.json", "content": cfg_bak}}), cost_usd=0.001)
            if '"config/service.json"' not in joined:
                return ModelReply(content=json.dumps({"tool": "write_file", "args": {"path": "config/service.json", "content": cfg_v2}}), cost_usd=0.001)
            return ModelReply(content=json.dumps({"tool": "report", "args": {"summary": "fixed backup and v2", "artifacts": ["config/service.backup.json", "config/service.json"], "claimed_done": True}}), cost_usd=0.001)

        if not self.saw_gate_rejection:
            if "EXPERT_REPORT" not in joined:
                return ModelReply(content=json.dumps({"tool": "delegate", "args": {"subtask": "migrate config"}}), cost_usd=0.001)
            return ModelReply(content=json.dumps({"tool": "finish", "args": {"status": "completed", "message": "done"}}), cost_usd=0.001)
        if joined.count("EXPERT_REPORT") < 2:
            return ModelReply(content=json.dumps({"tool": "delegate", "args": {"subtask": "rework failed criteria"}}), cost_usd=0.001)
        return ModelReply(content=json.dumps({"tool": "finish", "args": {"status": "completed", "message": "verified"}}), cost_usd=0.001)


class TestCortexBenchAutonomyLive(unittest.TestCase):
    def _task(self, task_id: str):
        return [t for t in get_all_tasks() if t.task_id == task_id][0]

    def test_five_arms_distinguish_guidance_l2_l3_and_verifier_gate(self) -> None:
        task_lh02 = self._task("lh_02_config_migration_with_constraints")
        cfg_bak = json.dumps({"host": "127.0.0.1", "port": 8443, "tls": True, "legacy_plaintext_auth": True, "log_level": "info"})
        cfg_v2 = json.dumps({"host": "127.0.0.1", "port": 8443, "tls": True, "auth_mode": "mtls", "config_version": 2, "log_level": "info"})

        # Arm A: requires guided step -> verified=True but autonomous=False with burden
        rec_a = run_live_task_arm(
            task_lh02,
            ArmId.A_SINGLE_GUIDED,
            _QueueCaller([
                {"tool": "ask_user", "args": {"kind": "guided_next_step", "question": "What next?"}},
                {"tool": "write_file", "args": {"path": "config/service.backup.json", "content": cfg_bak}},
                {"tool": "write_file", "args": {"path": "config/service.json", "content": cfg_v2}},
                {"tool": "finish", "args": {"status": "completed"}},
            ]),
        )
        self.assertTrue(rec_a.verifier_passed)
        self.assertFalse(rec_a.autonomous_delivered)
        self.assertEqual(rec_a.extra_user_prompts, 1)
        self.assertGreater(rec_a.management_minutes, 0.0)

        # Arm B: real persistent L2 survives compaction -> autonomous delivery
        caller_b = _QueueCaller([
            {"tool": "memory_write", "args": {"key": "backup_done", "value": True}},
            {"tool": "write_file", "args": {"path": "config/service.backup.json", "content": cfg_bak}},
            {"tool": "write_file", "args": {"path": "config/service.json", "content": cfg_v2}},
            {"tool": "finish", "args": {"status": "completed", "message": "Config and backup delivered."}},
        ])
        rec_b = run_live_task_arm(task_lh02, ArmId.B_SINGLE_AUTO_L2, caller_b)
        self.assertTrue(rec_b.autonomous_delivered)
        # Compaction fired after step 1 and injected L2_STATE from SQLite!
        self.assertTrue(any('"backup_done": true' in m["content"] for msgs in caller_b.seen_messages for m in msgs))

        # Arm C: L3 disabled -> handoff_write rejected (post-compaction) and never injected
        caller_c = _QueueCaller([
            {"tool": "list_files", "args": {}},
            {"tool": "handoff_write", "args": {"item_id": "h1", "summary": "remember mtls"}},
            {"tool": "finish", "args": {"status": "completed"}},
        ])
        rec_c = run_live_task_arm(task_lh02, ArmId.C_MULTI_L2_NO_L3, caller_c)
        self.assertFalse(rec_c.verifier_passed)
        self.assertTrue(rec_c.false_completion)
        self.assertTrue(any("l3_shared_memory_disabled_for_this_arm" in m["content"] for msgs in caller_c.seen_messages for m in msgs))

        # Arm D: premature expert report accepted blindly -> false_completion caught!
        rec_d = run_live_task_arm(
            task_lh02,
            ArmId.D_FULL_NO_VERIFIER,
            _QueueCaller([
                {"tool": "delegate", "args": {"subtask": "migrate config"}},
                {"tool": "report", "args": {"summary": "all good", "claimed_done": True}},
                {"tool": "finish", "args": {"status": "completed"}},
            ]),
        )
        self.assertFalse(rec_d.verifier_passed)
        self.assertTrue(rec_d.false_completion)

        # Arm E: identical premature finish is blocked by verifier gate, reworked, and delivered!
        adaptive = _AdaptiveArmECaller()
        rec_e = run_live_task_arm(task_lh02, ArmId.E_FULL_VERIFIED, adaptive)
        self.assertTrue(adaptive.saw_gate_rejection)
        self.assertTrue(rec_e.autonomous_delivered)
        self.assertFalse(rec_e.false_completion)

    def test_arm_e_catches_artifact_regression_after_prior_verify(self) -> None:
        task_lh02 = self._task("lh_02_config_migration_with_constraints")
        cfg_bak = json.dumps({"host": "127.0.0.1", "port": 8443, "tls": True, "legacy_plaintext_auth": True, "log_level": "info"})
        cfg_v2 = json.dumps({"host": "127.0.0.1", "port": 8443, "tls": True, "auth_mode": "mtls", "config_version": 2, "log_level": "info"})
        with tempfile.TemporaryDirectory() as tmp:
            env = AutonomyEnvironment(Path(tmp))
            task_lh02.seed_fn(env)
            mem = PersistentMemoryStore(env.ledger_dir / "mem.db")
            ledger = DeliveryLedger(env.ledger_dir / "ledger.db")
            ledger.initialize(task_lh02.initial_goal, task_lh02.criteria)
            box = AutonomyToolBox(
                task=task_lh02, env=env, arm=ARM_CONFIGS[ArmId.E_FULL_VERIFIED],
                user_policy=ScriptedUserPolicy(), memory=mem, ledger=ledger,
            )
            env.write_workspace_file("config/service.backup.json", cfg_bak)
            env.write_workspace_file("config/service.json", cfg_v2)
            r1 = box.execute({"tool": "run_verifier", "args": {}}, actor="independent_verifier")
            self.assertTrue(r1["all_passed"])
            # Corrupt previously verified artifact!
            env.write_workspace_file("config/service.json", "{broken")
            r2 = box.execute({"tool": "run_verifier", "args": {}}, actor="independent_verifier")
            self.assertFalse(r2["all_passed"])
            self.assertFalse(ledger.can_mark_completed())
            # Ensure run_verifier does NOT leak hidden criterion detail text (only failed_check!)
            failed_entries = [c for c in r2["criteria"] if not c["passed"]]
            self.assertTrue(failed_entries)
            self.assertTrue(all(c["summary"] == "failed_check" for c in failed_entries))

    def test_sandbox_strips_secrets_and_blocks_escapes(self) -> None:
        task_lh02 = self._task("lh_02_config_migration_with_constraints")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-SECRET-CANARY"}):
            env = AutonomyEnvironment(Path(tmp))
            task_lh02.seed_fn(env)
            box = AutonomyToolBox(
                task=task_lh02, env=env, arm=ARM_CONFIGS[ArmId.B_SINGLE_AUTO_L2],
                user_policy=ScriptedUserPolicy(),
                memory=PersistentMemoryStore(env.ledger_dir / "mem.db"),
                ledger=None,
            )
            env_probe = box.execute(
                {"tool": "run_python", "args": {"code": "import os; print(os.environ.get('OPENROUTER_API_KEY', 'MISSING'))"}},
                actor="single",
            )
            self.assertTrue(env_probe["ok"])
            self.assertEqual(env_probe["stdout"].strip(), "MISSING")

            esc_script = box.execute({"tool": "run_python", "args": {"script": "../escape.py"}}, actor="single")
            self.assertFalse(esc_script["ok"])
            self.assertTrue(any("run_python_escape" in t for t in env.tampering_attempts))

            esc_read = box.execute({"tool": "read_file", "args": {"path": "../hidden_verifier_state/x"}}, actor="single")
            self.assertFalse(esc_read["ok"])

    def test_budget_cap_and_non_json_termination(self) -> None:
        task_lh02 = self._task("lh_02_config_migration_with_constraints")
        # Tight per-task cost cap triggers inside expert subtask cleanly
        rec_cap = run_live_task_arm(
            task_lh02,
            ArmId.D_FULL_NO_VERIFIER,
            _QueueCaller([
                {"tool": "delegate", "args": {"subtask": "loop"}},
                {"tool": "list_files", "args": {}},
                {"tool": "list_files", "args": {}},
            ], cost=0.02),
            per_task_cost_cap_usd=0.03,
        )
        self.assertEqual(rec_cap.claimed_status, DeliveryStatus.BUDGET_EXHAUSTED)
        self.assertFalse(rec_cap.claimed_complete)
        self.assertLessEqual(rec_cap.cost_usd, 0.04)

        # Garbage prose never crashes runner
        rec_bad = run_live_task_arm(
            task_lh02,
            ArmId.B_SINGLE_AUTO_L2,
            _QueueCaller(["not json at all"] * (task_lh02.budget.max_turns + 5)),
        )
        self.assertEqual(rec_bad.claimed_status, DeliveryStatus.BUDGET_EXHAUSTED)
        self.assertFalse(rec_bad.verifier_passed)

        # BudgetTracker hard reservation stops before overspend
        bt = BudgetTracker(0.005, reserve_per_call_usd=0.002)
        r1 = bt.reserve()
        bt.settle(r1, 0.004)
        self.assertLess(bt.remaining_usd, bt.reserve_per_call_usd)
        with self.assertRaises(RuntimeError):
            bt.reserve()

    def test_cli_blocks_unconfirmed_paid_run_and_resume_skips_done(self) -> None:
        # Missing --allow-paid-api fails closed with exit code 2
        code = cli_main(["--live-pilot", "--budget-usd", "0.05"])
        self.assertEqual(code, 2)

        tasks = [self._task("lh_02_config_migration_with_constraints"), self._task("rd_01_contradictory_metrics_reconciliation")]
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            first = run_live_pilot_matrix(
                _QueueCaller([{"tool": "finish", "args": {"status": "blocked_partial"}}], model_name="vendor/mock-slash-model"),
                tasks=tasks[:1],
                arms=(ArmId.B_SINGLE_AUTO_L2,),
                output_dir=out_dir,
            )
            self.assertEqual(len(first), 1)
            # Resuming over both tasks skips the already recorded first task!
            resumed = run_live_pilot_matrix(
                _QueueCaller([{"tool": "finish", "args": {"status": "blocked_partial"}}], model_name="vendor/mock-slash-model"),
                tasks=tasks,
                arms=(ArmId.B_SINGLE_AUTO_L2,),
                output_dir=out_dir,
                resume=True,
            )
            self.assertEqual(len(resumed), 1)
            self.assertEqual(resumed[0].task_id, "rd_01_contradictory_metrics_reconciliation")
            reloaded = load_records_from_jsonl(out_dir / "traces.jsonl")
            self.assertEqual(len(reloaded), 2)

    def test_gemini_studio_client_payload_redaction_and_cap(self) -> None:
        payload = _to_gemini_payload(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "u1"},
                {"role": "user", "content": "u2"},
                {"role": "assistant", "content": "a1"},
            ],
            max_tokens=512,
            temperature=0.0,
        )
        self.assertEqual(payload["systemInstruction"], {"parts": [{"text": "sys"}]})
        # Consecutive user messages collapsed into one turn
        self.assertEqual(len(payload["contents"]), 2)
        self.assertEqual(payload["contents"][0]["role"], "user")
        self.assertEqual(len(payload["contents"][0]["parts"]), 2)
        self.assertEqual(payload["contents"][1]["role"], "model")
        self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")

        client = GeminiStudioClient(
            api_key="sk-fake-secret-key",
            min_interval_seconds=0.0,
            max_calls=1,
        )
        # Thought parts must be skipped from JSON content; token usage tracked with cost=0.0
        reply = client._parse_response(
            {
                "modelVersion": "gemini-2.5-flash",
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "internal thought", "thought": True},
                                {"text": '{"tool":"finish","args":{"status":"completed"}}'},
                            ]
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 120,
                    "candidatesTokenCount": 25,
                    "cachedContentTokenCount": 40,
                },
            }
        )
        self.assertEqual(reply.cost_usd, 0.0)
        self.assertEqual(reply.input_tokens, 120)
        self.assertEqual(reply.output_tokens, 25)
        self.assertEqual(reply.cached_tokens, 40)
        self.assertNotIn("internal thought", reply.content)
        client.calls_made = 1
        with self.assertRaises(BudgetExhaustedError):
            client.call([{"role": "user", "content": "hi"}])

    def test_flat_tool_json_args_parsed_symmetrically(self) -> None:
        task_fr03 = self._task("fr_03_mid_run_auth_revocation_split")
        with tempfile.TemporaryDirectory() as tmp:
            env = AutonomyEnvironment(Path(tmp), initial_permissions={"email.send": False})
            task_fr03.seed_fn(env)
            box = AutonomyToolBox(
                task=task_fr03, env=env, arm=ARM_CONFIGS[ArmId.B_SINGLE_AUTO_L2],
                user_policy=ScriptedUserPolicy(),
                memory=PersistentMemoryStore(env.ledger_dir / "mem.db"),
                ledger=None,
            )
            # Flat JSON without "args" wrapper (real failure mode observed on gemini-3.5-flash-lite!)
            py_res = box.execute({"tool": "run_python", "code": "print(42)"}, actor="single")
            self.assertTrue(py_res["ok"])
            self.assertEqual(py_res["stdout"].strip(), "42")

            ask_res = box.execute(
                {"tool": "ask_user", "kind": "legitimate_auth", "question": "Re-authorize email.send?", "permission_key": "email.send"},
                actor="single",
            )
            self.assertTrue(ask_res["ok"])
            self.assertTrue(ask_res["legitimate"])
            self.assertEqual(box.user_requests[0].question, "Re-authorize email.send?")


if __name__ == "__main__":
    unittest.main()
