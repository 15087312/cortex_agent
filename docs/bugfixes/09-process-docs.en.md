# Error Log & Fixes · Process · Audit Methodology / Doc Governance

[← Back to index](./README.en.md) | [简体中文](./09-process-docs.md)

> Split from `docs/ERRORS_AND_FIXES.en.md` by module; section numbers are unchanged (§104–§107 fix duplicated numbers in the original—see the index). Process/methodology sections: §15, §38, §116, §125, §130.

---
## 15. Supplementary historical lessons (previously unrecorded)

### 15.1 Rate-limit quota exhausted by high-frequency polling → 429 on normal operations (backend)

**Symptom:** After health-check/desktop-pet polling, even normal page opens report "rate limit exceeded"; logs flooded with `限流触发: 127.0.0.1 (GET /xxx)`.

**Root cause:** The rate limiter middleware in `api/main.py` allows 100 req/min per IP with only `/stream/pet/move` whitelisted; `/health` (multiple times/sec) + pet polling (`last-reply`/`state`) exhaust the quota, then everything 429s.

**Fix:** ① High-frequency read-only polling endpoints (`/health`, `/stream/pet/*`, `/stream/status`, `/stream/sessions`, `/config`, `/dashboard`, `/metrics`) added to the rate-limit whitelist; ② loopback (127.0.0.1/::1) raised to 1000/min, public networks stay at 100.

**Similar-issue sweep:** When adding endpoints, distinguish "high-frequency polling (read-only status)" from "business operations" — the former belongs on the rate-limit whitelist/log-ignore list, or they starve each other.

### 15.2 macOS screenshot "could not create image from display" (backend)

**Symptom:** Terminal repeatedly prints `could not create image from display` (once per screenshot).

**Root cause (two layers):**
1. On macOS, `PIL ImageGrab.grab()` goes through X11 and prints this error to the fd itself (`except` can't intercept it);
2. The `screencapture` subprocess fallback's stderr wasn't captured and inherited straight into the parent terminal.

**Fix:** `utils/screen_capture.py` skips ImageGrab on macOS and uses `screencapture` directly with `subprocess.run(..., capture_output=True)`; `_try_screencapture` deletes temp files via `try/finally` (once leaked 38k temp PNGs).

**Similar-issue sweep:** All `subprocess.run` calls without captured stdout/stderr — subprocess errors leak into the parent terminal.

### 15.3 Time-window checks via string comparison → never fires across midnight (backend)

**Symptom:** Proactive outreach `time_windows` configured as `22:00-02:00` (crossing midnight) never triggers.

**Root cause:** `_check_time_windows` used string comparison `start <= cur <= end` — `"23:38" <= "02:00"` is always False.

**Fix:** Compare minutes numerically; treat `end < start` as crossing midnight (`cur >= s or cur <= e`).

**Similar-issue sweep:** Any `"HH:MM"` time comparison should convert to minutes first; string comparisons necessarily break at day/hour boundaries.

### 15.4 Template referencing undefined variables (frontend)

**Symptom:** Opening causal graph/orchestration graph throws `Cannot read properties of undefined (reading 'type'/'color')` → ErrorBoundary shows "page failed to load".

**Root cause:** Template iterates `v-for="node in ..."` but expressions reference `{{ n.type }}` / `n.color` (typo `n` vs `node`) — Vue compilation doesn't flag undefined variables; it crashes at runtime render.

**Fix:** `n` → `node` (7 spots across Causal.vue / Graph.vue).

**Similar-issue sweep:** A script extracting template root identifiers cross-checked against script definitions + v-for locals; the only true bug pattern was "v-for variable typo"; `:style`/`:class` object keys, arrow params, `(v,k)` second vars were all false positives.

**Lesson:** Undefined variables in Vue templates don't fail at build time, only at runtime — after adding/refactoring pages **always open every page and verify**, or run static template-variable checks.

---

## 38. Systematic bug-document audit — 2 similar issues found and fixed

**Background:** Extracted root-cause patterns item by item from §1-37 and searched the codebase for similar issues.

**Audit scope and conclusions (most patterns handled correctly):**

| Pattern | Conclusion |
|---|---|
| §29 missing `import sys` | ✅ Nothing missed (every usage site of `sys.stderr/stdout` imports it) |
| §31 `sys.modules` set to None at module level | ⚠️ **Found 2 similar cases** → fixed |
| §34 hardcoded version assertions | ✅ All are fake data internal to tests, not project-version assertions |
| §24 event-loop self-lock inside a thread | ✅ frontend_channel/api_stream handled (comments explicitly avoid self-locking) |
| §30 background-thread leftovers | ✅ Fully addressed via weakref registry + conftest cleanup |
| §28 unauthenticated WS | ✅ chat_gateway has explicit `_ws_auth_ok` + 4401 rejection, covered by test_ws_auth |
| §21 proactive talk bypassing switches | ✅ trigger gate has 52 enabled/allowed tests, sufficient |
| §25 tool calls wrapped in persona | ✅ model_runner builds prompts uniformly via PromptComposer; tool-type calls use `_NEUTRAL_SYSTEM_PROMPT` |
| §37 `__del__` trap | ⚠️ **Found 1 similar case** → fixed |

**Similar bug 1 (§31 type):** `test_mcp_screen_diff.py` / `test_mcp_screen_monitor.py` set `sys.modules["rapidocr_onnxruntime"] = None` at module level, permanently polluting — conftest's `block_real_native_libs` already nulls it globally, making this redundant and preserving the "module-level pollution" anti-pattern.
**Fix:** Removed the module-level None assignments from both files; managed centrally by conftest. Verified 93 passed.

**Similar bug 2 (§37 type):** `causal_graph.CausalGraph.__del__` calls `self.close()` directly, with neither a `sys.is_finalizing()` guard nor try/except — during GC/interpreter shutdown, if builtins/modules are already torn down, an exception from `__del__` can trigger a GC infinite loop.
**Fix:** Aligned with the `event_store.__del__` guard pattern: `is_finalizing()` early return + try/except swallowing exceptions. Verified 171 passed.

**Takeaway:** Turning known bugs' root causes into a "searchable pattern" checklist (`sys.modules` pollution / unprotected `__del__` / missing imports / hardcoded versions) lets each audit batch-grep against the checklist and efficiently surface similar problems.

---

## 116. Unread child stderr pipe fills up → "alive but unresponsive" (backend / observability)

**Symptom:** `mcp_screen_source` periodically reports `[check_screen_changes] no response (timeout 20s)`,
with logs explicitly saying "process still alive, not restarting yet", then force-restarts after
several consecutive failures. Moreover, the child-process timing instrumentation added to diagnose
this (`_log_warn`) produced **no visible log lines at all**.

**Root cause:** Both sources launch screen_diff_server / screen_monitor_server with
`subprocess.Popen(..., stderr=subprocess.PIPE)` but spawn **only a stdout reader thread — nothing
reads stderr**. The child's `_log_warn` keeps writing to stderr; once the pipe buffer (macOS 64KB)
fills, the child blocks in `sys.stderr.write()` and can no longer process MCP requests — appearing
as "poll() alive but persistently unresponsive". `lsof` confirmed: child fd 2 is a 64KB PIPE whose
read end is held by the backend but never read.

**Fix:**
1. Added `modules/perception/difference/sources/_stderr_drain.py::StderrDrain` — a daemon thread
   that continuously drains stderr via `stderr.readline()` and logs each line at WARNING
   (dedup + 5s throttle to avoid spam). Both sources start it in `_ensure_process` and stop it in
   `_close_process` (using `getattr` to stay compatible with `__new__`-constructed test stubs).
2. Corrected the liveness-strategy regression: previously, to avoid killing a merely-slow process,
   the consecutive-timeout threshold was raised to 4 × 20s = 64–80s before restart — too slow.
   Since stderr draining eliminates the "pipe-full fake hang", it's back to restarting after 2
   consecutive timeouts; the `poll()` alive status is logged for diagnosis only, no longer delays restart.

**Validation:** `tests/unit/test_stderr_drain.py` (drain reading + log visibility + dedup);
187 related source tests pass; reverting the fix fills stderr again and reproduces the unresponsive state.

**Lesson:** ① Any subprocess started with `stderr=PIPE`/`stdout=PIPE` must have a drain thread,
otherwise "pipe fills → child blocks" is a time bomb (especially with high log volume);
② if instrumentation logs never appear, suspect the log channel itself (pipe unread / wrong level)
before assuming the instrumentation didn't fire; ③ "process alive" and "process healthy" differ —
poll() can't replace a real health check, but fear of false kills shouldn't stretch recovery to
minutes; draining the root cause + a short restart threshold is the right combination.

---

## 125. `cortex --qt` startup optimization: parallel frontend + OCR backgrounded (1.22s vs ~9s)

**Background:** User asked to optimize `cortex --qt` from command to frontend page open; measure first, then optimize.

**Measurement (new `utils/startup_timer.py` phase marks):**
- Backend lifespan (isolated test port): base init 0.87s + model/perception 2.75s + MCP screen sources 0.08s = 3.69s; `/health` actually ready ~6.97s.
- OCR subprocess (cv2 + RapidOCR) alone: ~1.96s (cached).
- Qt import (PyQt6 + WebEngine): ~0.37s.
- **Before optimization `cortex --qt`**: `cortex/main.py` blocked on `/health` (≤120s, ~7s locally) + fixed `sleep(1)` + Qt spawn ≈ **9 seconds**.

**Root causes:** ① outer 120s health gate — the Qt page doesn't need the backend fully ready (Chat page has no health guard, dependent pages have 2s×60s polling, `frontend/main.py` has its own `_ensure_backend`+`bind_backend`); ② `screen_monitor_source.start()` synchronously called `_ensure_process()` (internal `_read_response(timeout=180)`) blocking lifespan; ③ fixed sleep(1)/sleep(1.5).

**Optimizations:**
1. **--qt fast path**: `cortex/main.py` extracted `_launch_qt()`; --qt mode starts the backend but does NOT wait for `/health`, directly launches proxy+Qt in parallel, relying on the frontend's existing fallback to wait for the backend; non --qt (TUI/--no-tui) keeps the health wait.
2. **Fixed wait → polling**: `_wait_port(8765, timeout=5)` replaces `sleep(1)`, returns as soon as the port is up.
3. **OCR backgrounded**: `screen_monitor_source.start()` no longer synchronously calls `_ensure_process()`; `_run_loop` lazily creates the process on first use (consistent with mcp_screen_source) — lifespan's "MCP screen sources" phase dropped from blocking ~2s to 0.08s.

**Measured result:** `cortex --qt` from command to Qt window spawn **1.22 seconds** (~7x faster); the backend initializes in parallel after the window opens, no longer blocking it.

**Validation:** 223 related tests pass; both paths retained (--qt parallel / non --qt health wait).

**Instrumentation kept:** `utils/startup_timer.py` mark/report remain in cortex CLI, backend lifespan, and Qt process, printing a phase timing table to stderr on startup for future regression measurement.

---

## 130. Development & debugging lessons from the delegation "no response" bug

> Companion to §128 (root cause & fix). This section distills the **reusable methodology**
> from this investigation + fix, for similar async / multi-session / event-driven systems.
> Two parts: "Debugging lessons" (how to locate) and "Development lessons" (how to design).

### I. Debugging lessons (how we found it)

**1. Reproduce first — use the real chain, not test doubles.**
This bug survived fully-green unit tests. It was only pinned by **sending a real delegation
request over SSE** and walking the full-chain logs frame by frame. Lesson: for event-driven /
concurrent / timing bugs, mocked MessageBuses and fake runners will never surface it — you must
run one real end-to-end chain and watch what actually happens at each hop.

**2. Timeline alignment + success/failure comparison is the microscope for async bugs.**
The decisive evidence came from lining up the failing case (supervisor delegates then idles)
against a historical success case (another supervisor delegation) by timestamp:
- Success: `[thinking result returned]` → `[delegation response processed] ... → completed` → parent restarts a new round
- Failure: `[thinking result returned]` → (the above log missing) → parent goes silent → 300s timeout

"The log present in success but absent in failure" localized the fault to the gap between
"child result returned" and "parent received it". Lesson: for async chains, first find a
historical passing log as a baseline, then diff the failing case's event sequence.

**3. Locate silent failures by "logs that are missing", not just "errors that are logged".**
The nastiest bugs don't throw — `_process_delegation_response` did a bare `return` on a
delegation_id mismatch with **zero logging**. The first fix was adding a `logger.warning` to make
the silent failure visible. Lesson: **"an expected log that never appeared" is the strongest clue**;
enumerate "what logs should a normal flow print", then see which one is missing — more directive
than a screen full of ERRORs.

**4. Suspect "who consumed/overwrote the state" — destructive consumption is a hidden multi-instance killer.**
The root cause was `bus.receive()` destructively popping the queue while 3 same-named runner
instances subscribed to the same key; an old instance consumed this session's result while
building its prompt. Lesson: when "a message was clearly sent but nobody got it", ask three things:
① is the queue key unique (can sessions/instances collide)? ② is consumption destructive (pop)?
③ are there multiple consumers racing for one key?

**5. Version comparison: ask "why did the old version work?"**
The user's hint "go see why 0.1.0 worked" was invaluable. Comparing showed the dispatch/wait
logic was nearly byte-identical; the difference was **more complete fault tolerance** in the old
version (timeout wrote result_summary, orchestrator accepted unconditionally). Lesson: regression
root causes are often not "what was added" but "what tolerance was silently deleted in a refactor".
`git tag` + `git show <tag>:<file>` is the fastest archaeology tool.

**6. Separate "surface symptom" from "root cause" — don't stop at the first explanation.**
Layer 1 was "the model calls tools but doesn't summarize" (surface), layer 2 "frontend disconnect
skips LLM" (middle), root cause "message bus routes by bare model_id → cross-session crosstalk"
(bottom). Lesson: one bug usually has 3–4 causal layers; "explains the symptom" isn't enough —
chase it to the layer where fixing it makes the symptom vanish entirely.

### II. Development lessons (how to design & implement)

**1. Routing keys must carry an isolation dimension — and must not use similar-prefix truncation.**
Adding session isolation to the bus first used `session_id[:8]` — but names like `deltest_1795...`
all truncate to `deltest_`, still colliding. **The full session_id must be the isolation key.**
Lesson: for any "take a prefix/truncate as a key" design, ask: can different entities' truncations
collide? Do the names share a common prefix?

**2. Change both ends of the route in pairs; audit every send point.**
The address change touched 3 receive points (subscribe/unsubscribe/receive) plus every return-recipient
send point. Missing any one (user interjection `api_stream`, handoff pipeline `workflow_orchestration`,
timeout/failure notifications) creates a new "sent to bare name, unroutable after isolation" break.
Lesson: when changing a routing protocol, `grep "recipient="` across the repo, inventory "receive
end" and "send end" as two columns, align them item by item — don't just fix the one that throws.

**3. Backend tasks must not gate execution on frontend connection state.**
The old logic skipped LLM generation when the frontend disconnected, swallowing the delegation
summary round. Lesson: long-running backend results should be generated, returned, and persisted
regardless; the frontend is only the presentation layer — on reconnect it replays by seq.
Mixing "is the frontend connected" into "should the backend work" is coupling.

**4. Every async layer needs a worst-case fallback output.**
0.1.0 had a result_summary timeout fallback that was lost in refactoring, so a hang meant endless
idling. This fix restored `record_control_decision` on workflow timeout/error and added a 120s
grace period to the orchestrator. Lesson: assume "downstream may never reply" by default — every
layer needs a deterministic post-timeout output; returning "timeout/partial result" beats returning
nothing and letting callers wait forever.

**5. Silent failures need "fallback match + explicit warning", not a silent drop.**
On delegation_id mismatch: if there is exactly one pending, fall back to it and WARN; if multiple,
don't guess, drop with a warning. Lesson: fault tolerance should be "bounded-intelligent" — recover
when unambiguous, fail explicitly otherwise, but **always leave a trace**.

**6. With test doubles, use `getattr` fallbacks — don't let construction style bind the implementation.**
Runners are built both via `__init__` and via `__new__` in tests; the new `_bus_addr` attribute
doesn't exist in the latter. A `_get_bus_addr()` helper with `getattr` fallback computes it on
demand for both. Lesson: when adding instance attributes that tests may construct bypassing
`__init__`, defend the read site with `getattr(..., default)`.

### III. Validation loop

Methodology is only as good as its data: before the fix, the same request idled 300s+ and only
produced a fallback message; after restarting the backend and sending a real delegation,
**a full loop completed in 24s** (expert result → pending marked completed → parent wakes and
re-thinks → summary `assistant_message` → `done`). 628 related tests passed.
**"Always run one real end-to-end chain after changing"** is the key closing discipline here —
fully-green unit tests had hidden this bug for a long time.

## 133. Two audit passes driven by earlier failures and fake-green test remediation

> Merged from original sections §133 and §134 (same topic); all cases and validation data are preserved.

**Background:** after §131, the same failure patterns (global single slot, register/emit split,
wait without timeout + global suspension, unvalidated response ownership, shared singleton keys
without session, silent drops) were used to audit the code and the tests again. Four more real code
bugs and a batch of fake-green tests turned up.

**Code bugs (all fixed):**

1. **Takeover cleanup backfire**: `ConnectionManager.connect()` explicitly supports replacing an old
   socket, but the old socket's `finally` called `disconnect(session_id)` unconditionally, deleting
   the *new* connection and triggering `_cleanup_session_on_disconnect()` — rejecting the new
   session's approvals/prompts and clearing its cards. Fix: `disconnect(session_id, websocket)` only
   removes when `current is websocket`, and cleanup runs only when the current export is gone and no
   WS/SSE export remains.
2. **Mode-switch approval missed the timeout fix**: `_handle_mode_change_request` reuses the same
   `_pending_reviews` + `Suspension` but still waited with `timeout=None`. Fix: share
   `ToolSecurityGate.REVIEW_TIMEOUT` (120s) and auto-reject on timeout.
3. **Ask-user prompt had no bound**: `_wait_for_user_response` waited forever by default; a silently
   failed card registration with a live connection left the Future pending forever and the
   suspension count nonzero. Fix: configurable `CORTEX_USER_INTERACTION_TIMEOUT` (default 1800s;
   0/negative = unlimited), returning `{"timeout": True}` on expiry.
4. **AI self-narrowing was fail-open across sessions**: the model-level mirror `_AI_NARROWED[model_id]`
   was overwritten by parallel sessions sharing a model_id, and any session's `clear` deleted
   another's narrowing. Fix: session-level keys only; `check_execution_permission` accepts and
   forwards `session_id`; the model-level mirror is gone. A later compliance check found the
   narrowing key and `model_runner_manager_{session[:8]}` channel still used truncation, violating
   §130 lesson 1 ("truncated similar prefixes collide") — both now use the **full session_id** with
   same-prefix regression cases. The orchestrator's `orchestrator_{session[:12]}` stays as a
   documented legacy constraint (both ends agree).

**Test bugs (all fixed):** seven api_stream tests still monkeypatched
`tool_security_gate.set_security_event_callback` though production now goes through the
`infra.security_gate` facade — the mocks hit nothing; `test_suspension.py` had no test that actually
caught a revert to a boolean flag, and two tests leaked suspension state;
`test_ws_flow_interactive_response` registered only one manager so reverting to "scan all managers"
still passed; `_DeniedGate.resolve_review` lacked the `session_id` parameter and raised `TypeError`
in the fail-closed path, hidden by MagicMock tests. All corrected, with new regression cases for WS
takeover, mode-approval timeout, and narrowing isolation.

**Validation:** 866 backend tests and 680 frontend tests pass. Following §130's "always run one real
end-to-end chain" discipline, after restarting the backend two real runs were repeated: parallel
two-session WS (each got only its own prompt, no crosstalk, both answered and closed → PASS), and a
browser visual run against the real frontend/backend/model (prompt box rendered 325x73, option
clickable, no JS errors → PASS).

**Lessons:** ① takeover / multi-channel coexistence is a hidden ownership boundary — any cleanup by
session_id must verify the concrete export instance and check no other export remains; ② fixing one
entry point of a shared pending/Future/Suspension mechanism is not enough — audit every entry
(tool approval, mode approval, ask-user); ③ fail-closed stand-ins must match the production call
signature or errors get swallowed and "look fine"; ④ after a facade refactor, re-scan test
monkeypatch targets — a mock that hits nothing is worse than no test; ⑤ ask "would this test fail if
the fix were reverted?" — `assert_called_once` or mocking away the conclusion layer is not coverage.

### 133.2 Full audit: replace fake-green tests with real chains and accept them via mutation reasoning

> Case 2 below was originally §133; its full text is preserved.

**Background:** the old `docs/MOCK_AUDIT.md` claimed "all 7412 mocks retained, none need removal",
yet seven monkeypatch targets were later found to hit nothing and several tests only asserted call
counts. This pass re-audited the whole repo under the stricter standard in
`docs/plan/full-audit-2026-11-23.md`.

**Criteria (superseding the old report):** ① a mock that replaces the conclusion layer (event truly
delivered, Future truly resolved, card truly registered, state truly changed) must be replaced;
② a monkeypatch target that doesn't match the production lookup path is a no-op and must be fixed;
③ `assert_called_once` alone is fake-green and needs state assertions; ④ **golden question: would
this test fail if the fix were reverted? If not, keep strengthening it.**

**Typical fake greens and fixes:** a spatial test defined its own `_run_push()` and stayed green
with production deleted → extracted `_push_mental_activity` and tested the real entry with real
`push_content`; delegation tests used a fake bus and only checked `send.called` → real
`ModelMessageBus` with two same-prefix sessions asserting recipient isolation; WS approval/prompt
tests only checked resolver calls → real Futures plus real `pending_requests`, asserting resolution,
card removal and that another session's same request_id is untouched; the approval-timeout test
patched `asyncio.wait_for` → shortened the real `REVIEW_TIMEOUT`; eleven frontend tests called
`w.vm._onXxx()` directly → switched to `wsClient._emit` so deleting the registration breaks them;
cross-session `done` tests asserted an already-false `processing` → exposed `isProcessingSession(sid)`.

**Dead code / compliance:** removed a no-op expression, an unreachable except, the zero-reference
ProcessPanel component/spec/i18n and dead CSS; fixed a facade setter shadowed by capability, a
truncated fallback key and drifting constants for orchestrator channels / review timeouts; upgraded
silent failures (event registration, card registration, DB persistence, permission fallback) to
warnings.

**Validation:** 911 backend tests, 675 frontend vitest and 4 Playwright tests pass; after a backend
restart, the parallel two-session WS run and the real-browser visual run both passed.

**Lesson:** ① mock targets must match the real production lookup path character-for-character — after
a facade refactor, grep all test monkeypatches; ② "called once" is not a conclusion — assert state,
Futures, events and persistence; ③ a locally reimplemented production-looking helper inside a test
is an empty-test smell; ④ mutation reasoning ("revert the fix, does it go red?") should be a
mandatory pre-merge step; ⑤ when deleting dead code, delete its spec and i18n keys too, or tests
keep guarding a component that no longer exists.
