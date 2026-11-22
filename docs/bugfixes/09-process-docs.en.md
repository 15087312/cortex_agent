# Error Log & Fixes · Process · Audit Methodology / Doc Governance

[← Back to index](./README.en.md) | [简体中文](./09-process-docs.md)

> Split from `docs/ERRORS_AND_FIXES.en.md` by module; section numbers are unchanged (§104–§107 fix duplicated numbers in the original—see the index). 2 sections: §15、§38.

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
