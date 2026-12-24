# Project Engineering Conventions (CortexAgent / ai_backend)

**Language**: [English](./CONVENTIONS.en.md) | [简体中文](./CONVENTIONS.md)

> Distilled from historical debugging and audit retrospectives (see [`docs/bugfixes/README.en.md`](./bugfixes/README.en.md), especially §110, §130, §133, §143, §145, §149, §150, and §151). Mandatory guidelines for daily development, code review, and AI-assisted collaboration.

---

## 1. Git Commits & Change Granularity

1. **One intent, one subsystem**: each commit addresses a single clear problem or standalone feature slice. Do not bundle Skydive, Thinking, Frontend, DB, and Tools into a single 50+ file commit.
2. **Keep commits reviewable and revertible**: avoid 200+ file mega-commits (see §151: 3 mega-commits between Dec 12 and Dec 23 accounted for 97.2% of total churn, crippling `git bisect` and single-point `git revert`). Separate refactors from behavioral fixes.
3. **No vague commit messages**: use `<type>(<scope>): <specific intent>` (e.g., `fix(skydive): ...`). Reject catch-all titles like "update backend, frontend, and docs".
4. **End-to-end slice before expansion**: for real desktop/hardware/multimodal capabilities, ship a minimal verified end-to-end path on one execution backend before adding more executors or optimizations (see §151: `executors/accessibility.py` at 1,325 lines and `executors/browser.py` at 300 lines were added and deleted within 24 hours).
5. **Artifact and cache hygiene**: avoid committing compiled binaries (such as local helper executables) in routine code commits; after deleting a module, remove stale `__pycache__/*.pyc` files and scan the repo for zero source-level dangling references.

## 2. Security Boundaries & Single-Entry Guards (Fail-Closed)

1. **Route every entrypoint through one authorization gateway**: HTTP, WebSocket, `fast_path`, streaming multi-step, post-approval execution, and `pause`/`stop` must never bypass unified privacy, permission, and risk checks. `fast_path` may skip LLM inference only—never safety checks (see §150).
2. **Unknown state fails closed**:
   - When the privacy guard is active, `live_window is None` or an unverified foreground window must refuse physical execution—never skip checks silently behind `if live_window is not None:`.
   - Coordinate validation (incomplete pairs, `bool`, non-finite, non-numeric) must run unconditionally, even when `allowed_region` is unset.
   - HTTP middleware does not cover WebSockets; WS endpoints must independently enforce loopback/origin/session API key checks, and slow planning/tool calls must not block `pause`/`stop` frames on the same socket.
3. **Unified pause and stop semantics**: every pause/stop entrypoint (HTTP, WS, voice command, takeover monitor, window exit, session switch) must delegate to the orchestrator's single stop/pause method so capture stops, held keys/buttons release, `takeover` suspends, and generations bump consistently.
4. **Redact errors and logs**: never leak raw SDK exceptions, API keys, tokens, or sensitive screen content to frontend events, audit fields, or logs.

## 3. Concurrency, Async & Generation Cancellation

1. **Explicit loop bridging from worker threads**: never call `asyncio.get_running_loop()` and swallow `RuntimeError` inside audio or EventTap worker threads. Hold the main loop reference and dispatch via `run_coroutine_threadsafe` with a done-callback that logs exceptions.
2. **Prevent lock re-entrancy deadlocks**: never invoke external callbacks that may re-acquire `threading.Lock` while holding it (e.g., `feed_audio()` → `StreamingASR.feed()` → `_on_partial()`). Release the lock around snapshots/callbacks, or use `RLock` with documented lock ordering.
3. **Re-check generations across every async boundary**: after every `await` (`wait_for_change`, `sleep`, frame recapture `proposal_af`) and before dispatching or creating an approval, re-check `is_generation_current(gen)`. Starting a new goal (`set_goal()`) must not self-cancel the active task and must clear stale verification/state caches from prior goals.
4. **Strong references for background tasks**: avoid fire-and-forget `asyncio.create_task(...)`. Store tasks on the owner instance, attach a `done_callback` to retrieve/log exceptions, and cancel them explicitly during shutdown.
5. **Bounded queues and throttling for high-frequency events**: never spawn a thread per EventTap/polling event. Use one consumer thread + a bounded queue, and throttle high-frequency `mouseMoved` events in `pause_mode` (0ms pass-through on the first event).
6. **No silent exception swallowing**: ban bare or unlogged `except Exception: pass`/`return`. Intentionally ignored boundaries (e.g., `_queue.Full` sentinel drops on shutdown, unreadable `user_data` to prevent false takeover) must carry a brief explanatory comment or `logger.debug`.

## 4. Anti-Fake-Green, Falsification-First Testing & Contract Integrity

> **Core principle: tests should be challengers of the implementation, not its defenders.**

### 4.1 Falsification-First Testing

Do not test to "prove the system is right." Following Popperian falsification, **actively hunt for counterexamples (black swans) that prove the system violates a real business contract**.

- **Formal view**: let the contract proposition be

  $$\forall x \in D,\quad P(S(x)) = \text{True}$$

  where $D$ is the space of valid inputs, states, and concurrent executions, $S$ is the real system, and $P$ is the implementation-independent business contract. Testing searches for

  $$\exists x \in D,\quad P(S(x)) = \text{False}$$

  A single counterexample refutes correctness. Passing ten thousand tests without a counterexample only shows no violation was observed in those verified scenarios—it never proves correctness for all scenarios.
- **Contract-first, not implementation-first**:
  - *Verification mindset (risks inheriting implementation bugs as expectations)*: knowing Redis handles idempotency, mocking `redis.exists.return_value = True`, and asserting `payment.charge` was not called.
  - *Falsification mindset*: starting from the independent contract "the same payment request may charge at most once no matter how many times it is submitted," actively testing concurrent arrivals, charge success followed by DB commit failure, charge success followed by client timeout retry, expired idempotency keys, crashes between charging and recording state, and multiple concurrent instances against components as real as possible.

### 4.2 Guard Against Mocks That Shrink the Counterexample Space

Mocks are useful for deliberate fault injection and rare scenarios, provided **their behavior is grounded in real contracts** rather than silently removing failure modes:

| What can happen in the real system | What a distorted mock assumes |
|---|---|
| Database transaction conflicts | Saves always succeed |
| Cache and database drift apart | Returns pre-canned data |
| Network times out after the write actually succeeded | Raises a neat exception |
| Multiple components mutate state concurrently | Runs in a fixed sequential order |
| Upstream/downstream contract mismatch | Assumes contracts match identically |

### 4.3 Six-Question Review & Mutation Self-Check

Review every test—especially AI-generated tests—against these six questions:

| Review question | Purpose |
|---|---|
| What proposition is this test trying to falsify? | Clarify the target |
| Where does the proposition's validity come from? | Avoid invented contracts |
| What real defect would make this test fail? | Assess defect-detection power |
| Did mocking rule out potential failures? | Check counterexample coverage |
| Would a valid refactor break this test? | Avoid coupling to implementation details |
| What does a passing run actually prove? | Prevent over-claiming |

- **Mutation self-check**: describe a concrete buggy implementation that breaks the contract first, then verify the test actually catches it.
- **Mindset shift**: stop asking "the code works like this—how should I test it?" Ask **"even if this code looks completely right, under what conditions could it break the real business contract?"**

### 4.4 Repo-Specific Constraints

1. **Do not hide contract drift behind mocks**: data-shape contracts (e.g., `WindowDetector` returning `(title, app)` rather than `(app, title)`, SSE/WS event payload field names) require at least one integration test exercising the real producer and real field names (see §110, §133, §150).
2. **Test real concurrency and entrypoint boundaries**: keep non-bypass regression coverage (see `tests/integration/test_skydive_boundary_contracts.py`) for:
   - Real `WindowDetector` tuple shape flowing through privacy, coordinate mapping, and execution;
   - Real `feed_audio()` worker-thread path into `SkydiveOrchestrator` without deadlocking;
   - Real FastAPI `WS + SIMPLE_API_KEY` auth plus concurrent `pause`/`stop` cancellation while planning is in flight;
   - Invalid coordinates rejected without `allowed_region`, and partial stream timeouts setting `timed_out=True` with a `stream_timeout` audit entry.
3. **Reproduce dirty state first**: recreate the real failing condition before patching (see §149 stale dead PID). Never weaken assertions or shrink production safety thresholds (e.g., changing anti-truncation silence duration from `0.8s` to `0.3s`) to appease stale tests.
4. **Strict isolation**: never touch production databases or live `~/.cortex/backend_pid.json`. Use temp directories, `monkeypatch`, and `try/finally` teardown for global registries, background threads, and pipes.
5. **Mock external LLM API calls**: never hit live external LLM endpoints in unit or integration tests. Always mock model clients and streaming responses (including counterexamples such as malformed/truncated chunks, empty replies, multiple `tool_calls`, and token exhaustion) while keeping internal message buses, authorization gateways, persistence, and state machines real.

### 4.5 Historical Bug Hotspots & Priority Test Focus

Based on 164 fix-related commits across the latest 400 commits in this repository, the following areas are recurring defect hotspots and should receive priority during review and test authoring:

| Hotspot Module / File | Fix Count | Recurring Failure Modes | Priority Falsification & Regression Focus |
|---|---|---|---|
| `modules/thinking/core/model_runner.py` (plus `workflow_thinker.py`, `multi_model_orchestrator.py`) | 29 (77 in module) | Cross-session delegation bleed, zombie `pending` delegations, rework loops, cancel cross-writes, stale reply hijacking, lost `result_summary` on timeout | Dual-session concurrency with real `ModelMessageBus` + mocked LLM: slow replies, out-of-order returns, mismatched `delegation_id`, and mid-flight cancellation |
| `frontend/src` (`Settings.vue` 17, `Chat.vue` 16, `chat.js` 13, `api.js` 8) | 226 | Bubble replay mismatch, dual-session WS bleed, silent 404s after backend route removal, stale `dist/` builds | Keep `test_frontend_api_contract.py` green; when retiring backend routes, remove matching frontend pages, router entries, and API calls and run Vitest |
| `modules/thinking/api_stream.py` + `chat_gateway.py` | 18 + 9 | SSE/WS disconnect cleanup errors, broken approval/question callbacks causing hangs, streaming vs. persistence degradation drift | Test client mid-stream disconnect cleanup, persistence failure degradation contracts, and parallel approval timeouts |
| `config/settings.py` + `api/main.py` | 18 + 11 | Loopback auth bypasses, leaked secrets in logs/responses, concurrent config write loss | Regression-test unified fail-closed auth (missing key, spoofed `X-Forwarded-For`, non-loopback IPs) and secret redaction |
| `modules/desktop_pet/skydive_runtime` + `voice` | 34 + 17 | Unregistered single-step cancellation, coordinate/region guard bypasses (e.g., `bool`/non-finite inputs), lock re-entrancy, silent WAV false positives | Verify immediate cancellation during execution/approval waits, invalid coordinate & exclusion-region rejection, zero physical side effects in `dry_run`/`guide`, and audible WAV checks |
| `infra/tool_manager` + `modules/security_system` | 45 + 25 | Privilege/parameter boundary bugs in `update_persona`/`create_agent`/`resume_agent`/`stop_task`, parallel approval races, gateway bypasses | Verify permission boundaries, parameter bounds, and single-gateway routing (`authorize_and_dispatch`) for high-risk tools (including `send_owner_email`) |
| `infra/model/large_model_client.py` | 12 (33 in module) | Thinking-model token exhaustion, dropped multi-`tool_calls`, secret leakage in logs, inconsistent empty-response fallbacks | Feed mocked streaming chunk edge cases (truncation, partial JSON, multiple `tool_calls`, empty content) and verify log redaction and fallback text |

> **Keep structural guard tests green**: repository-wide guardrails (`test_frontend_api_contract.py`, `test_exception_hygiene.py`, `test_seam_catalogue.py`) catch silent regressions; fix underlying code, frontend references, or catalogue drift promptly instead of leaving them red or weakening assertions.

## 5. File Size & Long-Function Governance

1. **Watch oversized files and functions**: keep new/edited functions under ~100 lines when practical; when touching functions **≥150 lines**, evaluate staged extraction (see [`GOD_FILE_REFACTORING_DESIGN.md`](./GOD_FILE_REFACTORING_DESIGN.md)).
2. **Current extraction hotspots** (as of `b2dca79d`):
   - `modules/desktop_pet/skydive_runtime/fast_executor.py`: `_run_streaming_fast_step` (703L, nested `_executor_worker` 393L)
   - `modules/desktop_pet/skydive_runtime/orchestrator.py`: 2,016L (`run_step` 363L, `run_goal_loop` 333L)
   - `modules/desktop_pet/skydive_runtime/planner.py`: `parse_v2_decision` (217L)
   - Adjacent large files: `Settings.vue` (2,034L), `model_runner.py` (1,810L), `Pet.vue` (1,749L), `frontend/pet/index.html` (1,353L inline JS)
3. **Compatibility-preserving splits**: use Facade + re-exports for high fan-in modules to keep existing `import` paths and `monkeypatch` targets intact.

## 6. Runtime Environment & Hygiene

1. **Single primary Python environment**: standardize on one primary runtime environment for development and verification to avoid `.venv311` (Python 3.11) vs. conda `ai_backend` (Python 3.13) drift and mixed `.pyc` caches.
2. **Verification gates**:
   - After Python edits, run `py_compile` and targeted `pytest` suites; when touching error handling, check with AST scan that no new silent `except` blocks were introduced.
   - After frontend edits, run targeted `vitest` and `npm run build` as appropriate.
   - Report only exact commands and counts actually observed; explicitly call out skipped checks.
3. **Post-deletion cleanup**: grep for dangling references and clear stale `__pycache__/*.pyc` files whenever deleting modules.

## 7. Documentation & Bugfix Sync

1. **Bugfix log updates**: follow [`docs/bugfixes/README.en.md`](./bugfixes/README.en.md) — append `## <next>. <title>` to the matching module file (**Symptom → Root cause → Fix → Verification → Lessons**), update `README.md`/`README.en.md`, `ERRORS_AND_FIXES.md`/`ERRORS_AND_FIXES.en.md`, and the `.en.md` mirror.
2. **High-risk behavior changes**: log changes that alter default safety policies, permissions, or production contracts awaiting sign-off in [`docs/bugfixes/pending.en.md`](./bugfixes/pending.en.md).
3. **Keep reports honest**: readiness claims and test counts in dev/audit reports must reflect real call chains and verified outputs—never equate unit-test counts with end-to-end readiness.
