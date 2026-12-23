# Error Log & Fixes · Desktop Pet

[← Back to index](./README.en.md) | [简体中文](./07-desktop-pet.md)

> Split from `docs/ERRORS_AND_FIXES.en.md` by module; section numbers are unchanged (§104–§107 fix duplicated numbers in the original—see the index). 2 sections: §103, §109.

---
## 103. Desktop pet "frontend receives no messages": proxy leaks the upstream SSE + native tool_calls missing the assistant echo (frontend proxy + pet loop)

**Symptom:** In the desktop app (frontend on 8765, proxying `/api` to the backend) the pet page's reply bubble stays empty; after refreshing or reopening the page, new messages still receive no tokens. The backend log shows the pet still producing a self-talk round every ~30s and writing it to history. The Qt pet window that talks to 8080 directly is unaffected.

**Root cause (two compounding bugs):**

1. **The proxy never closes the upstream SSE when the browser disconnects.** `frontend/server.py::_proxy_sse` used `requests.iter_content` to block on the upstream; it only noticed the client was gone when a write failed. Between two pet thinking rounds there can be 20–30s of silence with no writes at all. The proxy therefore kept the upstream connection alive, uvicorn never saw a disconnect, and `PetEngine.stream_chat`'s `finally` (which cancels the queued job) never ran: the `max_loop_rounds=0` continuous thinking kept spinning and occupied the serial `PetTaskQueue`, so requests from a freshly opened page queued behind it and received no tokens.
2. **Native tool_calls rounds never echoed the assistant message back into history.** When `_think` got `response.message.tool_calls` it only returned `{tool, params, tool_call_id}`, and `_react_cycle` then appended the `role="tool"` observation. On the next request that tool message had no preceding `assistant(tool_calls)`, so OpenAI-compatible providers returned 400: `Messages with role 'tool' must be a response to a preceding message with 'tool_calls'`. The SSE stream only carried `event: error` + `done`, so the frontend showed no content.

**Fix:**

1. `_proxy_sse` now uses `http.client` + a dedicated reader thread + 0.5s polling: `select` + `recv(MSG_PEEK)` returning EOF means the browser is gone, so the loop exits immediately; `finally` closes both `resp` and `conn` to tear down the upstream (for EOF-delimited responses such as `Connection: close`, `conn.sock` is `None` and the real fd lives on `resp.fp`). After connecting, the read timeout is widened to `SSE_IDLE_TIMEOUT` so the 5s connect timeout does not kill normal thinking gaps.
2. Before returning a native tool call, `_think` appends `ChatMessage(role="assistant", content=raw or None, tool_calls=[tc])` to the real `messages` list (`msgs` is only this round's request copy), so every `role="tool"` message is immediately preceded by the matching `assistant(tool_calls)`.

**Tests:**
- `tests/unit/test_frontend_server.py::test_proxy_sse_closes_upstream_when_client_disconnects`: a raw socket simulates a browser disconnect and asserts the upstream notices within 5s (previously never).
- `tests/unit/test_pet_react_custom_loop.py::test_native_tool_call_roundtrip` gains an assertion that the message before `role="tool"` is an `assistant(tool_calls)` carrying the same `tool_call_id`.
- Live check: a pet request through the 8765 proxy with the client aborted after 20s produced no new history rows within 80s (previously it kept spinning for 3+ minutes); tool-call rounds now produce normal content.

### 103.1 Deadlock with the reader thread when closing upstream on disconnect (follow-up)

**Symptom:** After the 103 fix, "refresh stops the loop" worked in most cases, but while the
upstream stayed **silent** (the usual state between two thinking rounds) the proxy thread hung
in `resp.close()` until the next frame or the 300s idle timeout. Every refresh therefore leaked
one upstream connection and one proxy thread — the same class of problem 103 addressed.

**Root cause:** The upstream reader thread blocks in `resp.read1()` holding the
`HTTPResponse.fp` (`BufferedReader`) lock; the main thread's `resp.close()` needs that same
lock, so they wait on each other. `conn.close()`, queued after `resp.close()`, never ran.

**Fix:** `_proxy_sse` keeps `up_sock = conn.sock` after `conn.connect()` (a
`Connection: close` response clears `conn.sock`), and the `finally` block calls
`up_sock.shutdown(SHUT_RDWR)` first so the blocking read returns EOF immediately, then closes
`resp` and `conn`.

**Tests:**
- `tests/unit/test_frontend_server.py::test_proxy_sse_client_disconnect_stops_immediately`
  asserts the disconnect path shuts down before closing and closes both response and connection.
- `tests/leak/test_leak_frontend_proxy.py`: thread count does not grow after 60 proxies;
  with a silent upstream and 5 client disconnects, 5/5 upstream connections must close within
  10s (0/5 before the fix).
- `tests/integration/test_frontend_proxy_stream.py`: a real uvicorn backend asserts the SSE
  generator receives `CancelledError` after the client disconnects.
- `tests/integration/test_frontend_proxy_stream.py::test_browser_disconnect_stops_pet_engine`:
  real uvicorn + real pet routes + real `PetEngine`/`PetTaskQueue`/`CustomLoop`/SSE with only the
  external model replaced by a local fake client. It first reads two `round_complete` frames to
  prove continuous thinking is running, then lets the model enter a **silent period** (the only
  case the old proxy could not detect), closes the browser connection, and asserts the thinking
  task receives `CancelledError`. Negative control: disabling the disconnect check (`if False`)
  makes this test fail.

---
## 109. Pet voice completely broken while every test passed: fake audio + fake routes + wrong VAD assumption (desktop pet + frontend)

**Symptoms (four user-visible failures):**

1. Turning on "realtime listening" in settings does nothing; the pet page's microphone chip stays "Idle" while nothing is actually listening.
2. The pet never speaks (silent TTS), yet the status line reports a working TTS backend.
3. The master switch no longer matches the last saved value after a refresh (sometimes auto-launching the window).
4. The persona page cannot rename, a new persona inherits the current content, delete acts on the "selected" persona, and switching silently drops edits.

**Root causes (five independent defects):**

1. **Frontend called a route that does not exist.** The settings page read the master switch with `GET /config/{key}`; the backend only has `GET /config` (whole config) and `PUT /config/{key}`. The 404 was swallowed by `catch { /* silent */ }`, so the switch stayed at its default.
2. **The microphone belonged to the wrong process.** Realtime voice was captured with `getUserMedia` in the pet window (QWebEngine)/browser, which QtWebEngine denies for local pages and which only exists while the page is open — the backend (the side that must interrupt TTS and merge transcripts) never got audio.
3. **Wrong VAD assumption.** The fixed energy threshold was 300 while this machine's ambient RMS median is ~375 → every frame counted as speech, so the state was permanently "listening" and fired constantly.
4. **Only one, already-dead TTS path.** `output_system.tts` used edge-tts, whose service returns `403 Invalid response status`; `TTSEngine.available` only probes whether the package imports, so the status always claimed availability while synthesis returned `None`.
5. (Found while testing) **Stopping the microphone crashed the process.** `stop()` called `stop_stream()`/`terminate()` first while the capture thread was blocked in `read()`, touching freed PortAudio objects → `Bus error` took down the backend.

**Fixes:**

- **Resident backend listener** `modules/desktop_pet/voice/mic_listener.py`: pyaudio 16 kHz capture → energy VAD segmentation → single ASR worker; the capture thread never blocks. VAD is adaptive: sample 700 ms of ambient audio at start, take the median as the noise floor, threshold `max(configured, floor × 2.2)` (capped at 8000), plus 90 ms onset debounce and a 240 ms minimum voiced length; the EMA floor is clamped at 1.0 to avoid denormal decay. Detected speech immediately interrupts TTS. `stop()` now sets `_running=False` → joins the capture thread → closes the stream → terminates.
- **Local TTS chain** `voice/tts.py`: Piper (`data/models/piper/*.onnx`, cached per process) → macOS `say` (Chinese voice) → edge-tts fallback; new `wav_is_audible()` validates the artifact (≥0.15 s and 16-bit peak ≥8), so silence/empty shells fail over to the next backend; `_EDGE_HINT` remembers a real failure so the status stops claiming edge is usable.
- **Speech semantics** `modules/desktop_pet/speech.py`: the model wraps what should be spoken in `<say>…</say>`; everything else is inner monologue (persisted, displayed, used for thinking, never spoken). Without tags: user just spoke → speak everything; own thinking → stay silent.
- **Transcript injection + cooldown wake-up**: `submit_utterance()` buffers transcripts and restarts the timer on each new utterance; after `min_think_interval` of silence they are merged into one user message that wakes a round. New read-only `GET /stream/pet/voice/status` (polling never creates an engine singleton).
- **Frontend**: the master switch reads the whole `GET /config`; listening state comes from the backend (the pet window only displays it and no longer grabs the mic); when not running the chip says "Not listening" instead of "Idle"; the persona page is rebuilt as a list (with an in-use marker) plus an independent editor (rename + save/cancel/activate/delete with confirmation; creation starts from an empty form and activates immediately).
- **Empty-tick backoff → user-no-reply backoff**: `CustomLoop._no_reply_streak` increments only when the user spoke and the whole turn produced no reply, and resets on any reply; the multiplier is 2^n capped by `idle_backoff_max`, and the model's own empty ticks no longer affect it.
- **Three more artifact/lifecycle defects fixed during the wrap-up**: a silent 8-bit WAV counted as audible, the TTS output directory resolved against cwd (so `/audio` could point elsewhere — synthesis succeeds, playback 404s), and the `PetTaskQueue` worker never shut down with `stop()` (a pending task errors after the loop closes). All three have regressions; see “Real defects the new tests caught” in §110.

**Why 647 frontend + 166 backend tests all passed anyway:** see §110 (fake audio doubles, fake frontend routes, synthetic data sharing the implementation's assumption, and real ASR being disabled by conftest).

**Verification (measured, not mocked):**

- `say` produced a real 3.92 s / 22050 Hz / RMS 4006 WAV; after resampling to 16 kHz Whisper returned `你好,我是你的捉蟲,今天也要开心哦`.
- The real microphone opened successfully: `energy threshold 766.7 / noise floor 348.5 / state idle` (no more false triggers when quiet).
- `pytest tests/unit/test_pet_voice.py tests/unit/test_pet_voice_tts_chain.py tests/unit/test_frontend_api_contract.py tests/unit/test_pet_store_personas.py` → 46 passed; real-device `-m external` → 3 passed; `vitest src/pages/Pet.spec.js` → 38 passed.

**Lesson:** for features that only "work" when you can see/hear them, assert on the **artifact** (a WAV's duration and waveform, a real microphone's noise floor), not on return values and logs. Cross-boundary calls need a route contract test, otherwise frontend mocks turn 404s into `{}`.

---

## 118. Pet memory extraction switches to a per-conversation-turn threshold + stale comment cleanup

**Background:** §117 changed main-chat memory extraction to "per-owner message-count threshold"; the pet still extracted on "the first final answer of every user-initiated conversation" (the `memory_scheduled` debounce in `pet_engine.py`), too frequent. Now unified to **extract once every 30 user turns** (reuses `MEMORY_EXTRACT_THRESHOLD`, default 30).

**Implementation:**
- New table `PetStore.pet_memory_extract` (persona_id PK, pending_count, last_history_id watermark, last_extract_time), auto-created by `_init_schema` on old DBs.
- `PetStore.add_history` now returns the new row id (for count dedup, backward-compatible).
- `bump_memory_extract_count(pid, history_id)` (no double count for the same id), `reset_memory_extract_count`, `get_history_after_id` (un-extracted dialogs after watermark).
- `PetMemoryBank.should_extract(pid)` (threshold reached), `schedule_batch_extract` / `_batch_extract` (one reduce over all un-extracted dialogs after the watermark, then advance watermark + reset count; reuses `_pending` mutex).
- `pet_engine.on_message`: increments turn count on user-message persist; on assistant output, if `should_extract`, schedules batch extraction (tool observations / proactive thinking don't trigger; one schedule per send).
- Old `schedule_extract` kept as a compat method (tests still use it), no longer called in production.

**Stale comment cleanup:** `config/settings.py` (both `MEMORY_SUMMARY_ENABLED` spots), `chat_light/continuous_thinker.py` (top flow + `_extract_memory` docstring), `memory/event_reducer.py`, `memory/__init__.py`, `README.md`, `docs/ARCHITECTURE.md`, `docs/MEMORY_INJECTION.md`, `docs/KNOWLEDGE_BASE_DESIGN.md` — "extract at session end / every turn" → "threshold-triggered".

**Concepts clarified (this Q&A):**
- **Conscience feedback** (`Conscience.analyze_feedback`, agent every turn): the LLM judges which concepts used this turn were confirmed/contradicted by the reply; confirmed node +0.05, neighbor edges +0.02, contradicted node -0.1 — an "experience calibration loop".
- **Conscience causal tree** (`Conscience._get_causal_knowledge`): `EventRetrieval` events → nodes → `CausalTree.expand_node` (evidence + cause chain + effect chain) → fills the inner-monologue prompt; differs from deep recall's `trace_up/down` (which has confidence/time-window filters and incremental updates).
- **Dead code**: `set_node_confidence`/`set_edge_confidence` (early "AI explicit calibration" design, replaced by conscience feedback / auto boost), `merge_similar_nodes` (graph granularity maintenance, no scheduler) — no production callers repo-wide (only tests; no reflection/API exposure). Kept conservatively this round (public methods, external plugins may reach them via get_instance), only annotated.

**Validation:** 136 pet/memory tests pass; new table migration verified on an old DB; all changed files py_compile clean.

---

## 120. Configurable pet tool whitelist + tool-call cards (reuse ToolCard)

**Request:** Make the hardcoded pet tool whitelist user-configurable; bring the chat page's tool-call cards to the pet page.

**Fact-check:** The memory "read_text_file upgraded to read that reads images" doesn't match the code — no exact `read` tool among 139 tools; `read_text_file` (plain text, explicitly rejects images), `read_image_file` (image→vision model), `read_multiple_files`, `directory_tree` remain separate. `tool_view.READ_TOOLS` only had `read`/`read_file`; this change adds the real tool names so cards render correctly.

**Backend:**
- `pet_config` new column `tools_whitelist TEXT` (JSON array, '' = use default whitelist), wired through `_init_schema`/`_migrate`/`_DEFAULT_ROW`/`_CONFIG_KEYS`/`get_config`/`update_config` (old DBs auto-migrate). Default = current `CustomLoop.PET_TOOL_WHITELIST` (17 tools).
- `PetConfigRequest` adds `tools_whitelist: Optional[List[str]]`.
- `CustomLoop._allowed_tools(cfg)`: config value if present (plus built-in sleep), else default; `_native_tools`/`_tool_listing` read the allowed set via class attr `_run_allowed_tools`; `_react_cycle` uses it for whitelist checks. `tools_enabled` master switch still applies.
- **SSE tool events**: `_react_cycle` gains `on_tool(kind, info)` emitting `tool_call`/`tool_result` around tool execution (with call_id/name/args/status, view via `present_call`/`present_result`); `pet_engine.stream_chat` encodes these as `\x00TOOL\x00`+JSON sentinels in the existing token queue; `api.py` recognizes the sentinel → `event: tool` SSE frame; frontend builds/updates cards by call_id.
- `tool_view.READ_TOOLS` adds `read_text_file`/`read_image_file`/`read_multiple_files`.

**Frontend (Pet.vue):**
- Settings page adds "Allowed tools" checkbox area: candidates from `endpoints.tools()` (all tools), with a search box; selection writes `cfg.tools_whitelist`, saved via `updatePetConfig`. Empty = default whitelist.
- Message-area tool bubbles changed from crude `m.tool.name` text to `<ToolCard :trace="m.tool" />` (same component as chat); `pumpSse` handles `evt.tool` `tool_call` (create trace)/`tool_result` (update status/preview/view by call_id). Fixed a latent bug where the old handler referenced undefined `_uid`.
- i18n zh/en adds 5 keys; added picker styles.

**Safety note in UI copy**: enabling tools like `exec_command` grants the pet those capabilities; pet tool calls bypass ToolSecurityGate (only the global WORKSPACE_DIR constrains paths, empty = unrestricted by default).

**Validation:** 181 pet backend tests + 673 frontend tests pass; new tests for config roundtrip, _allowed_tools, SSE tool frame, tool_view mapping; real SQLite verified old-DB migration + 17-item default whitelist.

**Lesson:** ① A frontend handler doesn't mean the backend emits events — Pet.vue had a dead `evt.tool` handler (also referencing an undefined var) until the SSE source was added; ② sentinel-in-existing-queue avoids changing many function signatures (keeps test stubs compatible); ③ configurable whitelist keeps "empty = default" semantics for old DBs and backward compatibility.

---

## 150. Skydive 2.x real-desktop regressions, concurrency deadlocks & safety-bypass fixes (2026-12-12 → 2026-12-23, Pet / Skydive)

**Symptom:** Despite broad unit-test pass counts, real-machine testing and strict audits of Skydive 2.0/2.1 uncovered dropped voice commands and a deterministic partial-transcript deadlock, simultaneous failure of privacy allowlisting / AX PID lookup / browser detection, keystrokes firing with `auto_execute=False`, WS bypassing HTTP auth and head-of-line blocking `pause`, invalid coordinates crashing execution/verification when `allowed_region` was unset, partial streaming timeouts returning as normal completions, unthrottled `mouseMoved` events in `pause_mode`, unlogged `except Exception: pass` blocks, and latent `NameError` bugs.

**Root cause:**
1. **Cross-module contract drift masked by mocks**: `WindowDetector` returns `(title, app)`, whereas `skydive_runtime` unpacked `(app, title)`. Unit tests mocked `("Google Chrome", "Docs")`, causing inverted allowlist behavior, macOS AX rejecting all apps, and CDP failing to recognize real browsers.
2. **Cross-thread & lock re-entrancy bugs**: `ws_handler` invoked `_on_partial`/`_on_final` inside `asyncio.to_thread`; calling `asyncio.get_running_loop()` and swallowing `RuntimeError` silently dropped voice commands. Holding a non-reentrant `threading.Lock` in `feed_audio()` while synchronously calling `_on_partial()` caused a deterministic deadlock; `set_goal()` called `bump_generation()` and cancelled the current voice task.
3. **Inconsistent multi-entrypoint guards (fail-open bypasses)**: `fast_path` returned early before approval/risk/allowlist checks; HTTP middleware did not cover WS, and WS `instruction`/`approve` skipped permission checks while blocking the receive loop; 4 separate `pause` paths missed stopping `takeover`; `_dispatch_action` skipped secondary privacy checks when `live_window is None`; `privacy.py` exited early without `allowed_region`, letting bad coordinates crash `int(...)`.
4. **Async boundaries, lifecycle leaks & loose thresholds**: streaming fast path missed `is_generation_current(gen)` after `wait` / `proposal_af` recapture; partial `TimeoutError` dropped timeout metadata and audit records; `command_stream` only pruned terminal states and left `payload`/`delta_buffer` behind on some transitions; background `create_task` calls lacked exception retrieval callbacks; `verifier.py` accepted corner flicker or 1.0–1.4 AA jitter as `verified=True`.
5. **Code hygiene & latent `NameError`s**: `primitives.py` lacked a top-level `import time` (`Type` pre-focus `time.sleep(0.08)` would crash); `native_capture.py::capture_fresh_once()` had a stray `if self._proc is proc:`; multiple broad unlogged `except Exception: pass/return` handlers hid failures across `primitives.py`, `takeover.py`, and `native_capture.py`.
6. **Over-built executor churn**: `executors/accessibility.py` (1,325L) and `executors/browser.py` (300L) accumulated PID fail-open, Windows COM threading, viewport-offset, and tab-ambiguity bugs before being removed to converge on physical input + virtual cursor.

**Fix (`4ce7f438` → `b2dca79d`):**
- Removed deprecated `executors/accessibility.py`, `executors/browser.py`, and `scripts/audit_skydive.py` (0 dangling source references).
- `action_executor.py`: physical actions always fetch `live_window` and fail closed (`cancelled`, `[LIVE_WINDOW_UNVERIFIED]`) when privacy guard is active and `live_window is None`.
- `privacy.py` / `fast_executor.py` / `verifier.py`: moved coordinate validation (incomplete pairs, `bool`, non-finite, non-numeric → `INVALID_COORDS`) ahead of the `allowed_region` early return and guarded `int(...)` casts; tightened `title_only_change` to `global_diff < 1.5 and local_diff < 1.5` and required `local_diff >= 4.0 or global_diff >= 2.5` for pointed clicks.
- `fast_executor.py`: re-checks `is_generation_current(gen)` after `proposal_af` recapture on both `call_tool` and `needs_confirm`; partial `TimeoutError` writes a `stream_timeout` audit entry, emits `command_cancelled`, and sets `timed_out=True` / `timeout_reason`.
- `command_stream.py`: added `_clear_terminal_payload_locked()` across all terminal transitions and extended `_prune_commands_locked()` to evict oldest non-executing records down to 256 (hard cap 512).
- `orchestrator.py`: attached strong refs and `_log_bg_task_error` done-callbacks to `dual_llm.aclose` and `_probe_server_context_limit`.
- `takeover.py`: kept the single bounded `Queue(64)` EventTap consumer and added `0.10s` `mouseMoved` throttling in `pause_mode=True` (0ms first event).
- `primitives.py` & `native_capture.py`: added top-level `import time` (and `typing.List`), removed stray `self._proc is proc`, and added `logger.debug(...)` to broad unlogged `except` blocks (AST check: 0 silent handlers in `primitives.py`/`native_capture.py`, 5 documented/benign branches left in `takeover.py`).
- Updated stale tests: `test_pet_mic_listener.py` (`0.8s`) and `petDockHtml.spec.js` (`pet_display_mode = 'both'`).

**Verification:** `py_compile` passed on all 9 modified `skydive_runtime` modules; frontend `petDockHtml.spec.js` **1 passed**; backend pytest (`HOME=/tmp/cortex_test_home /opt/anaconda3/envs/ai_backend/bin/pytest`): final rerun after `takeover.py` logging edit (`test_skydive_brutal_regressions.py` 24 + `test_command_stream.py` 3 + `test_skydive_v2_runtime.py` 72) **99 passed**; earlier batch before `takeover.py` logging edit (`test_pet_mic_listener.py` 25 + `test_skydive_miniskydive_ports.py` 22 + `test_input_controller.py` 24 + `test_skydive_spec_replication.py` 5) **76 passed**.

**Lessons:** ① Funnel all actions (including `fast_path` and post-approval) through one fail-closed gateway; ② keep non-mock integration tests for real `WindowDetector` tuple shape, real `feed_audio()` threading, and real `WS + API key` auth; ③ re-check generations after every `await`/recapture, track background tasks, and eliminate unlogged broad `except`s. See [`docs/CONVENTIONS.en.md`](../CONVENTIONS.en.md).
