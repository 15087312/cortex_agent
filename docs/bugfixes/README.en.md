# Error Log & Fixes · Index

**Language**: [English](./README.en.md) | [简体中文](./README.md)

> This directory collects the project's bug-fix records, split by module from the original
> `docs/ERRORS_AND_FIXES.en.md` (107 sections). Sections §108–§135, §142–§163 were added later
> (§78/§127/§129/§132/§134 were merged into their duplicate-topic sections).
> Section numbers match the original, so
> historical references (`ERRORS_AND_FIXES.md §N`) still work—the old path is now a redirect.
> High-risk behavior changes awaiting confirmation live in [`pending.en.md`](./pending.en.md).

## Structure

| Module | Sections |
|--------|----------|
| [Backend · Thinking / Model / Tools / Delegation](./01-backend-thinking.en.md) | 29 |
| [Backend · Memory / Causality / Mental Activity / Perception](./02-backend-memory.en.md) | 15 |
| [Backend · Config Persistence & Security](./03-backend-config-security.en.md) | 14 |
| [Frontend · Chat / Bubbles / Replay / Multi-session](./04-frontend-chat.en.md) | 15 |
| [Frontend · Pages / Styling / Build / Buttons](./05-frontend-ui.en.md) | 7 |
| [Realtime · WS / SSE / Push / Proxy / TUI](./06-realtime-streaming.en.md) | 8 |
| [Desktop Pet](./07-desktop-pet.en.md) | 5 |
| [Testing / CI / Environment / Dependencies](./08-testing-ci.en.md) | 34 |
| [Process · Audit Methodology / Doc Governance](./09-process-docs.en.md) | 15 |

> The memory-safety testing framework lives in [`../MEMORY_LEAK_TESTING.en.md`](../MEMORY_LEAK_TESTING.en.md).

## Numbering fixes

The original reused four numbers (§40/§41/§42/§43 each appeared twice; the later one was a
follow-up entry). To keep the log searchable, the four later sections became §104–§107 and
each notes its original number; all other numbers are unchanged. References to `§1–§103`
in code comments and other docs therefore remain valid.

| New | Original | Topic |
|-----|----------|-------|
| §104 | §40 (2nd) | Frontend cannot reach backend: IPv6 localhost trap + proxy test blind spot |
| §105 | §41 (2nd) | Mental-activity box disappears after switching sessions |
| §106 | §42 (2nd) | Environment perception not injected into the LLM context |
| §107 | §43 (2nd) | File perception effectively dead — pipeline severed |

## Adding an entry

1. Append `## <next number>. <title> (backend/frontend/…)` to the matching module file; keep the
   shape **Symptom → Root cause → Fix → Tests** (optionally **Regression** / **Similar-issue sweep**).
2. Add a row at the end of the "Full index" table below: No. / Module / Title / File.
3. Update the English mirror (`<stem>.en.md`) and `README.en.md` together.
4. If the change alters a production behavior contract and needs human sign-off, also record it in
   [`pending.en.md`](./pending.en.md).

## Full index

| No. | Module | Title | File |
|-----|--------|-------|------|
| §1 | Thinking/Model | OpenAI tool message orphan reference → tool-call infinite loop (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §2 | Memory/Causality | Classified memory tool load failure — dangling import (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §3 | Chat/Bubbles | WebSocket send without retry → silent message loss (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §4 | Chat/Bubbles | Virtual scrolling → new messages not rendered (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §5 | Chat/Bubbles | Stop button changes UI only, never notifies backend (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §6 | Pages/Styling | Native confirm/prompt blocks Qt WebEngine (frontend) | [05-frontend-ui](./05-frontend-ui.en.md) |
| §7 | Pages/Styling | UI used emoji, violating the CSS icon convention | [05-frontend-ui](./05-frontend-ui.en.md) |
| §8 | Chat/Bubbles | New session has no effect (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §9 | Memory/Causality | Unrelated historical memories injected, polluting context (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §10 | Thinking/Model | Interactive wait timeout (ask_user_intent / approvals) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §11 | Memory/Causality | Approval result not returned to model + blackboard lifecycle issues | [02-backend-memory](./02-backend-memory.en.md) |
| §12 | Realtime | Bare frontend fetch paths all 404 under the 8765 static proxy (frontend) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §13 | Config/Security | settings double @property → multi-agent thinking crash (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §14 | Pages/Styling | Session graph return_to node has empty tier → nodes/edges dropped by layout (frontend/backend) | [05-frontend-ui](./05-frontend-ui.en.md) |
| §15 | Process/Docs | Supplementary historical lessons (previously unrecorded) | [09-process-docs](./09-process-docs.en.md) |
| §16 | Memory/Causality | Blackboard shared memory: role alias mismatch (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §17 | Chat/Bubbles | Bugs already fixed during the old-JS → Vue migration | [04-frontend-chat](./04-frontend-chat.en.md) |
| §18 | Config/Security | Global settings toggle was decorative (backend/frontend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §19 | Thinking/Model | Automated-replacement NameError at runtime + duplicate index name (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §20 | Testing/CI | Test fakes diverged from real model fields (backend) | [08-testing-ci](./08-testing-ci.en.md) |
| §21 | Thinking/Model | Proactive-outreach bypasses global/session switches (backend) + tests polluting prod DB | [01-backend-thinking](./01-backend-thinking.en.md) |
| §22 | Pages/Styling | Full-button audit methodology + startup shortcut `shortcut_keys` was decorative (frontend/backend) | [05-frontend-ui](./05-frontend-ui.en.md) |
| §23 | Pages/Styling | Two root causes of "details button does nothing": DOM position + broken build (frontend) | [05-frontend-ui](./05-frontend-ui.en.md) |
| §24 | Realtime | send_json_from_thread self-deadlock inside the event-loop thread → conversation errors (backend) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §25 | Thinking/Model | Utility-style one-shot LLM calls got agent personas forced onto them (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §26 | Chat/Bubbles | Chat attachments "won't send": three contract breaks in a chain + missing test infrastructure (frontend/backend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §27 | Testing/CI | macOS dual libomp segfault/abort + test-vs-production environment audit (backend/environment) | [08-testing-ci](./08-testing-ci.en.md) |
| §28 | Config/Security | Unauthenticated WebSocket + 0.0.0.0 binding + execution_mode injection + approval-future disconnect leak (security audit critical) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §29 | Config/Security | config/settings.py missing `import sys` → latent NameError (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §30 | Testing/CI | ScreenMonitor background-thread leftovers → random hangs in full pytest runs (backend/testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §31 | Testing/CI | test_detect_text OCR ordering pollution — sys.modules set to None at module level (backend/testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §32 | Testing/CI | BytesIO internal buffer invisible to pympler — leak-detection blind spot (test infra) | [08-testing-ci](./08-testing-ci.en.md) |
| §33 | Testing/CI | Local proxy fake-ip resolves example.com to a private IP → SSRF protection false positive (test env) | [08-testing-ci](./08-testing-ci.en.md) |
| §34 | Testing/CI | test_api version assertion outdated (2.0.0 vs actual version) (testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §35 | Testing/CI | macOS forbids resource.setrlimit(RLIMIT_AS) below current usage (test infra) | [08-testing-ci](./08-testing-ci.en.md) |
| §36 | Testing/CI | sys.getallocatedobjects() removed in Python 3.13 (test infra) | [08-testing-ci](./08-testing-ci.en.md) |
| §37 | Testing/CI | EventStore.__del__ triggers a GC infinite loop on a fake faiss index (backend/testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §38 | Process/Docs | Systematic bug-document audit — 2 similar issues found and fixed | [09-process-docs](./09-process-docs.en.md) |
| §39 | Thinking/Model | mypy fix introduces a regression: input_controller idempotency broken (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §40 | Memory/Causality | Deep recall lacks a noise guard → irrelevant queries fabricate causal chains (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §41 | Memory/Causality | Cross-scenario event pollution of corroboration + self-reinforcing incremental linking (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §42 | Memory/Causality | Explicit-attribution guard over-kills same-chain events (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §43 | Memory/Causality | Single-node causal-chain noise and repetitive flooding (backend/display) | [02-backend-memory](./02-backend-memory.en.md) |
| §44 | Testing/CI | Random CI full-suite flake — `set_event_loop(None)` residual pollution (testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §45 | Testing/CI | Random CI full-suite flake — `/tools` route assertion (testing, root cause not reproduced) | [08-testing-ci](./08-testing-ci.en.md) |
| §104 *(renumbered)* | Realtime | Frontend cannot reach backend: IPv6 localhost trap + test blind spot in the frontend proxy layer (frontend/backend) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §46 | Thinking/Model | Model client caches stale config → changing API URL/Key has no effect (backend/missing hot-reload) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §47 | Thinking/Model | Pure-chat persona ignores orchestration active status → disabled agent's persona force-applied (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §48 | Thinking/Model | Similar-issue sweep: systematic audit of hardcoded persona selection / config caching | [01-backend-thinking](./01-backend-thinking.en.md) |
| §49 | Memory/Causality | Psychological-activity (conscience) dialog cache accumulates across sessions (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §50 | Memory/Causality | Causal graph doesn't follow memory libraries → causal knowledge pollutes across libraries (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §51 | Memory/Causality | Psychological activity displays chain-of-thought instead of inner monologue (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §105 *(renumbered)* | Memory/Causality | Psychological-activity box disappears after switching sessions — mental events not persisted (frontend/backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §52 | Testing/CI | CI test-failure triage: missing PyQt6 environment + tests depending on real user config (testing/environment) | [08-testing-ci](./08-testing-ci.en.md) |
| §53 | Testing/CI | Config-fingerprint rebuild constructs a real client in test environments → `API key 不能为空` (backend/testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §54 | Testing/CI | CI `/tools` route assertion failure — fastapi 0.141 lazy `_IncludedRouter` (testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §55 | Testing/CI | Dependency version drift — CI installs latest, local stays old (`>=` pins nothing) | [08-testing-ci](./08-testing-ci.en.md) |
| §106 *(renumbered)* | Memory/Causality | Environment perception not injected into the LLM context — dd1ee8b refactor regression (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §56 | Config/Security | Persona has two storage sources + feedback-loop node set not session-isolated (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §107 *(renumbered)* | Memory/Causality | File-perception feature effectively dead — collection-to-consumer pipeline severed (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §57 | Thinking/Model | Thinking-mode tool loop reports 400: assistant message doesn't return reasoning_content (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §58 | Testing/CI | socket/subprocess tests falsely killed by the 20s timeout in CI full runs (testing/CI) | [08-testing-ci](./08-testing-ci.en.md) |
| §59 | Thinking/Model | delegate_task's wait_seconds parsed but never forwarded — supervisor-set subordinate timeout always falls back to 300s (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §60 | Thinking/Model | think_once's outer 120s nested timeout overrides the runner's THINK_TIMEOUT — the supervisor-set timeout gets swallowed (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §61 | Thinking/Model | Delegation chains unreconstructable + think context lost after timeout (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §62 | Thinking/Model | thinking_result's two production paths disagree on delegation_id semantics — RuntimeExpert path uses task_id, blackboard delegation chain finds nothing (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §63 | Thinking/Model | start_runner's delegation-node record overwrites delegate dispatch's record — delegation role name replaced by identity.role (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §64 | Thinking/Model | The resume-thinking "continue from interruption" instruction accumulates across repeated timeout retries (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §65 | Memory/Causality | Blackboard final_response set but never persisted — final reply lost after restart (backend) | [02-backend-memory](./02-backend-memory.en.md) |
| §66 | Testing/CI | Test directly tampers with the global singleton ToolRegistry._tools — 69 failures in full CI runs (test pollution) | [08-testing-ci](./08-testing-ci.en.md) |
| §67 | Thinking/Model | New control tool read_context wrongly added to all tiers — expert privilege overreach (backend/testing) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §68 | Realtime | Todo panel's 3-second polling → WS event push + pull-on-demand (frontend/backend) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §69 | Chat/Bubbles | Frontend context-usage display reads low — context_tokens excludes tool-call history (backend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §70 | Thinking/Model | Model call failure: 'NoneType' object is not iterable —— SSE stream delta.tool_calls is null (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §71 | Chat/Bubbles | Extra standalone "Thinking" bubbles appear after switching sessions (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §72 | Chat/Bubbles | Runtime vs restore path inconsistency (similar-issue sweep) — expert bubble count / thinking-area attribute name (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §73 | Chat/Bubbles | Restore-path tool traces double-counted + approval text polluting the thinking area (frontend/backend, §71 class) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §74 | Chat/Bubbles | Architectural root cure: runtime and restore share one classification rule (frontend refactor) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §75 | Pages/Styling | AI ordered-list output overflows the bubble boundary (frontend styling) | [05-frontend-ui](./05-frontend-ui.en.md) |
| §76 | Thinking/Model | After long idle periods: "Task was destroyed but it is pending!" (leftover asyncio Event.wait, backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §77 | Config/Security | Authorization page API Key exposure and redundancy (manual input + plaintext display; merged former §78) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §79 | Thinking/Model | Delegation role-name resolution hardcoded (delegation_port ROLE_TO_IDENTITY, backend, §77-class hazard) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §80 | Thinking/Model | "Thinking Ns" timer counts from session connection, not the current task (backend api_stream) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §81 | Testing/CI | Vercel deployment failure: pyaudio compilation requires portaudio.h (server/headless environment dependency governance) | [08-testing-ci](./08-testing-ci.en.md) |
| §82 | Realtime | Multi-session parallelism: single WS connection + global processing state caused cross-session interference (frontend ws client / chat store / Chat.vue) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §83 | Thinking/Model | After disabling a supervisor/expert on the orchestration page, the System Prompt still stitched in their context (capability tables didn't filter enabled state) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §84 | Thinking/Model | After switching the commander on the orchestration page, startup still targeted orchestrator and was refused by the toggle (orchestrator hardcoded identity) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §85 | Chat/Bubbles | Multiple utterances by the same AI merged into one bubble (frontend expert-bubble mechanism) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §86 | Config/Security | personas.yaml contents lost / system-prompt override vanishes after restart (config persistence risk) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §87 | Config/Security | personas.yaml concurrent writes lose updates — no process-level lock (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §88 | Config/Security | settings.json concurrent writes lose updates (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §89 | Config/Security | delete_custom_agent cascades four independent read-modify-writes, losing data (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §90 | Config/Security | _save_personas_yaml swallows exceptions — callers assume success (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §91 | Chat/Bubbles | switchToSession replay path merges multiple outputs of the same identity (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §92 | Thinking/Model | _session_dialog_history concurrent overwrite — two requests on one session clobber each other (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §93 | Thinking/Model | TurnContext fragments overwritten by source — same-source different-content lost (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §94 | Chat/Bubbles | thinking-content substring dedup over-kills — short text swallowed by longer containing text (frontend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §95 | Thinking/Model | Thinking timeout charged the whole round — tool execution ate the budget, UI silent for minutes (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §96 | Config/Security | Cross-process config write race — a thread lock cannot protect multiple processes (backend) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §97 | Thinking/Model | plan mode blocked read-only delegation too — empty keyword list still returned a block (backend) | [01-backend-thinking](./01-backend-thinking.en.md) |
| §98 | Realtime | New events only worked in the browser — TUI saw no tools, SSE buffered until the end, replay mis-ordered a round (cross-client) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §99 | Realtime | SSE saw no tool/streaming frames; TUI did not accept the answerable frame (backend + TUI) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §100 | Realtime | SSE sessions treated as "frontend disconnected": handshake skipped the LLM turn, pushes only targeted WS, disconnect left state behind (backend) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §101 | Chat/Bubbles | Replay merged multiple supervisor/expert outputs into one bubble — `entry_type` was not persisted (frontend + backend, §85/§91) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §102 | Config/Security | `settings.json` parse failure silently became `{}` — one save wiped all config (backend, §88 leftover) | [03-backend-config-security](./03-backend-config-security.en.md) |
| §103 | Pet | Desktop pet "frontend receives no messages": proxy leaks the upstream SSE + native tool_calls missing the assistant echo (frontend proxy + pet loop) | [07-desktop-pet](./07-desktop-pet.en.md) |
| §109 | Pet | Pet voice fully broken while tests were green — fake audio/fake routes/wrong VAD assumption + mic stop order crashing the process (pet + frontend) | [07-desktop-pet](./07-desktop-pet.en.md) |
| §110 | Testing | Post-mortem on "all green, all broken" — doubles replacing the conclusion, frontend mocks turning 404 into `{}`, real ASR disabled by conftest, contract checker silently skipping calls, tests depending on local config/database (testing) | [08-testing-ci](./08-testing-ci.en.md) |
| §111 | Release/packaging | Release upload rejected with `size must be less than 2147483648` — `.app` symlinks expanded into a 5.4GB zip (release) | [08-testing-ci](./08-testing-ci.en.md) |
| §112 | Release/encoding | Windows PyInstaller dies in seconds — CJK `print` in the spec vs the cp1252 console (release) | [08-testing-ci](./08-testing-ci.en.md) |
| §113 | Testing/CI | coverage job killed by the global 60s timeout — real-tree scans + coverage tracer (testing/CI) | [08-testing-ci](./08-testing-ci.en.md) |
| §114 | Chat/Bubble | Switching personas makes all history bubbles show the new persona — identity name missing at the unified push outlet (frontend + backend) | [04-frontend-chat](./04-frontend-chat.en.md) |
| §115 | Testing | Post-mortem: the identity-name bug stayed green — unit tests only assert "was called", frontend mocks replace the conclusion (methodology) | [08-testing-ci](./08-testing-ci.en.md) |
| §116 | Process/Observability | Unread child stderr pipe fills up → "alive but unresponsive" (backend) | [09-process-docs](./09-process-docs.en.md) |
| §117 | Memory/Causal | Memory extraction refactor: two chains per turn → per-owner message-count threshold + retrieval isolation + emotion memory (backend + frontend) | [02-backend-memory](./02-backend-memory.en.md) |
| §118 | Pet | Pet memory extraction switches to a per-conversation-turn threshold (30 turns) + stale comment cleanup | [07-desktop-pet](./07-desktop-pet.en.md) |
| §119 | Memory/Causal | Causal-graph confidence daily cap never persisted + conscience feedback unbounded — remove dead code, add a shared increment method | [02-backend-memory](./02-backend-memory.en.md) |
| §120 | Pet | Configurable pet tool whitelist + tool-call cards (reuse ToolCard) | [07-desktop-pet](./07-desktop-pet.en.md) |
| §121 | Thinking/Model | Multi-model dispatch: supervisor/expert bubbles + 5s delegation coalescing + inspect live status + real-time interjection | [01-backend-thinking](./01-backend-thinking.en.md) |
| §122 | Thinking/Model | Verified supervisor/expert visibility + ownership + new-instance-per-delegation, fixed 3-level hierarchy display | [01-backend-thinking](./01-backend-thinking.en.md) |
| §123 | Thinking/Model | Child runner failure propagation fix: visible to parent + frontend + queries + timeout clears pending | [01-backend-thinking](./01-backend-thinking.en.md) |
| §124 | Thinking/Model | Multi-session broadcast cross-talk fix: per-session emitter + session_id routing | [01-backend-thinking](./01-backend-thinking.en.md) |
| §125 | Process/Startup | `cortex --qt` startup optimization: parallel frontend + OCR backgrounded (1.22s vs ~9s) | [09-process-docs](./09-process-docs.en.md) |
| §126 | Realtime | Fast-startup races: API key detection 403 + first-paint 502 without retry (merged former §127) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §128 | Thinking/Model | "No response" sessions: delegation placeholder treated as completion + log pollution + model degeneration | [01-backend-thinking](./01-backend-thinking.en.md) |
| §128 | Thinking/Model | Delegation "dispatched then nothing": bus routed by model_id causes cross-session crosstalk | [01-backend-thinking](./01-backend-thinking.en.md) |
| §130 | Process/Methodology | Development & debugging lessons from the delegation "no response" bug | [09-process-docs](./09-process-docs.en.md) |
| §131 | Realtime | Ask-user hang and fix regression: event break, per-session routing, fail-closed approvals, ref-counted suspension (merged former §132) | [06-realtime-streaming](./06-realtime-streaming.en.md) |
| §133 | Process/Methodology | Two audit passes driven by earlier failures and fake-green test remediation (merged former §134) | [09-process-docs](./09-process-docs.en.md) |
| §108 | Pages/Styling | Session list / input widened by long text — missing units in Vue inline sizes + flex children without min-width:0 (frontend styling) | [05-frontend-ui](./05-frontend-ui.en.md) |
| §135 | Memory/Causal | Conscience feedback merged into memory summary — no per-turn standalone model call | [02-backend-memory](./02-backend-memory.en.md) |
| §142 | Process/Methodology | Full-repo dead-code audit: AST scan + per-function pros/cons + batched execution | [09-process-docs](./09-process-docs.en.md) |
| §143 | Process/Methodology | Detect silent excepts and always-True code: trace consumers, compare promise vs guarantee | [09-process-docs](./09-process-docs.en.md) |
| §144 | Process/Methodology | Functional review of deletions: coverage check; the only gap (screen.diff) judged not worth restoring | [09-process-docs](./09-process-docs.en.md) |
| §145 | Process/Methodology | Context capacity: all-mock green, real-machine failure — DB verbatim cross-check, reverse verification, wait for effects not flags (methodology) | [09-process-docs](./09-process-docs.en.md) |
| §146 | Process/Methodology | Removing living dead code (single L3 + demo nodes) + research on continuous_think value / 300s wait / subagent dispatch (methodology) | [09-process-docs](./09-process-docs.en.md) |
| §147 | Process/Methodology | Wiring anti-fabrication rule + forced-closure fallback: live tests caught greedy regex, reverse verification against fake-green (methodology) | [09-process-docs](./09-process-docs.en.md) |
| §148 | Process/Methodology | Todo clear path and session cleanup; context-preview scrolling fix | [09-process-docs](./09-process-docs.en.md) |
| §149 | Process/Startup | Abnormal startup exit: stale dead PID watchdog insta-kill + dual-backend port-8080 race + late single-instance lock | [09-process-docs](./09-process-docs.en.md) |
| §150 | Pet | Skydive 2.x real-desktop regressions, concurrency deadlocks & safety-bypass fixes (incl. AX/CDP removal) | [07-desktop-pet](./07-desktop-pet.en.md) |
| §151 | Process/Retro | 11-day fix history retrospective: mega-commits, short-lived churn & fake-green remediation | [09-process-docs](./09-process-docs.en.md) |
| §152 | Testing | CortexBench claim evidence and human intervention measurement | [08-testing-ci](./08-testing-ci.en.md) |
| §153 | Testing | CortexBench matched assistance, claim checks and shared limits | [08-testing-ci](./08-testing-ci.en.md) |
| §154 | Testing | CortexBench sample duplication and reviewed event calibration | [08-testing-ci](./08-testing-ci.en.md) |
| §155 | Testing | CortexBench evidence and delivery decisions | [08-testing-ci](./08-testing-ci.en.md) |
| §156 | Testing | CortexBench runtime business checks | [08-testing-ci](./08-testing-ci.en.md) |
| §157 | Testing | CortexBench software behavior and success reporting coverage | [08-testing-ci](./08-testing-ci.en.md) |
| §158 | Testing | CortexBench submission snapshots and blind AI review | [08-testing-ci](./08-testing-ci.en.md) |
| §159 | Testing | CortexBench cross-session authorization and final reporting | [08-testing-ci](./08-testing-ci.en.md) |
| §160 | Thinking/Model | Retry and usage accounting for empty model replies | [01-backend-thinking](./01-backend-thinking.en.md) |
| §161 | Thinking/Model | Cross-session report grants and revocation during a task | [01-backend-thinking](./01-backend-thinking.en.md) |
| §162 | Testing/CI | Mypy errors in result submission and asynchronous workflows | [08-testing-ci](./08-testing-ci.en.md) |
| §163 | Testing/CI | Linux CI failures: sandbox signal, global capability leak, optional dependencies, and integration auth | [08-testing-ci](./08-testing-ci.en.md) |
