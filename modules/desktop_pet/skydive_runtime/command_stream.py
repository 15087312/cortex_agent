"""Skydive 风格流式命令状态机、帧代际栅栏与分阶段耗时遥测（适配 DeepSeek + STT 文本链路）。

对齐核心机制：
1. `DisplayFrameFence`：跟踪 `display_generation` 与 `frame_seq`，切屏或过期帧直接拦成 `StaleDisplayInput`；
2. `CommandStageTiming`：记录采集锚点到注入完成的各阶段毫秒耗时（类似 `AVASTiming`）；
3. `CommandStreamStateMachine`：处理 `begin / delta / ready / cancelled` 四态流式命令，
   支持 `delta` 边收边执行、`nack` 抢占作废队列、以及输出 `computer.command.results` 回执；
4. `parse_ndjson_updates`：将 DeepSeek 流式 NDJSON 行转换为增量命令更新。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

CommandOp = Literal["begin", "delta", "ready", "cancelled"]
CommandState = Literal["pending", "streaming", "ready", "executing", "executed", "failed", "cancelled"]

# Skydive 17 个标准动作动词集合（用于校验与提示词对齐）
SKYDIVE_ACTION_VERBS = frozenset({
    "click", "drag", "move", "scroll",
    "type", "press", "hotkey", "paste",
    "launch", "spotlight", "space_left", "space_right",
    "wait", "screenshot",
    "canvas", "confirm", "hangup",
})


def now_ms() -> float:
    return time.time() * 1000.0


@dataclass(frozen=True)
class FrameAnchor:
    """单帧时钟与代际锚点（替代 H.264 SEI NTP 时间戳）。"""

    frame_seq: int
    display_generation: int
    capture_ts_ms: float
    display_id: str = "primary"


class DisplayFrameFence:
    """帧代际栅栏：切屏或显示上下文切换时递增 `display_generation`，拦截旧画面过期坐标。"""

    def __init__(self, *, initial_display_id: str = "primary") -> None:
        self._lock = threading.Lock()
        self._frame_seq: int = 0
        self._display_generation: int = 1
        self._display_id: str = str(initial_display_id or "primary")
        self._last_anchor: Optional[FrameAnchor] = None

    @property
    def frame_seq(self) -> int:
        with self._lock:
            return self._frame_seq

    @property
    def display_generation(self) -> int:
        with self._lock:
            return self._display_generation

    @property
    def last_anchor(self) -> Optional[FrameAnchor]:
        with self._lock:
            return self._last_anchor

    def stamp_frame(
        self,
        display_id: Optional[str] = None,
        *,
        capture_ts_ms: Optional[float] = None,
    ) -> FrameAnchor:
        """为新采集帧签发单调递增 `frame_seq`；若显示器切换则同时递增 `display_generation`。"""
        ts = float(capture_ts_ms if capture_ts_ms is not None else now_ms())
        with self._lock:
            target = str(display_id) if display_id is not None else self._display_id
            if target != self._display_id:
                self._display_id = target
                self._display_generation += 1
            self._frame_seq += 1
            anchor = FrameAnchor(
                frame_seq=self._frame_seq,
                display_generation=self._display_generation,
                capture_ts_ms=ts,
                display_id=target,
            )
            self._last_anchor = anchor
            return anchor

    def advance_display_generation(self, reason: str = "display_switch") -> int:
        """显式递增显示代际（如用户切 Space / 全屏切换 / 窗口变化）。"""
        _ = reason
        with self._lock:
            self._display_generation += 1
            return self._display_generation

    def validate(
        self,
        *,
        frame_seq: Optional[int] = None,
        display_generation: Optional[int] = None,
        max_frame_lag: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """校验命令携带的帧代际是否仍然有效。"""
        with self._lock:
            cur_gen = self._display_generation
            cur_seq = self._frame_seq
        try:
            gen_val = None if display_generation is None else int(display_generation)
            seq_val = None if frame_seq is None else int(frame_seq)
            lag_val = None if max_frame_lag is None else int(max_frame_lag)
        except (TypeError, ValueError):
            return False, "StaleDisplayInput: invalid frame_seq/display_generation"
        if gen_val is not None and (isinstance(display_generation, bool) or gen_val != cur_gen):
            return False, f"StaleDisplayInput: display_generation={display_generation} != current={cur_gen}"
        if lag_val is not None and seq_val is not None:
            if isinstance(frame_seq, bool) or seq_val < 0 or seq_val > cur_seq or (cur_seq - seq_val) > lag_val:
                return False, f"StaleDisplayInput: frame_seq={frame_seq} invalid or lags current={cur_seq} by >{lag_val}"
        return True, ""


@dataclass
class CommandStageTiming:
    """分阶段耗时拆解（毫秒），随 `computer.command.results` 回传供瓶颈定位。"""

    capture_ts_ms: Optional[float] = None
    stt_ready_ts_ms: Optional[float] = None
    send_ts_ms: Optional[float] = None
    first_token_ts_ms: Optional[float] = None
    begin_ts_ms: Optional[float] = None
    ready_ts_ms: Optional[float] = None
    inject_start_ts_ms: Optional[float] = None
    exec_done_ts_ms: Optional[float] = None

    @staticmethod
    def _delta(start: Optional[float], end: Optional[float]) -> Optional[float]:
        if start is None or end is None:
            return None
        return round(max(0.0, float(end) - float(start)), 2)

    def as_dict(self) -> Dict[str, Optional[float]]:
        return {
            "input_prep_ms": self._delta(self.capture_ts_ms, self.send_ts_ms),
            "stt_to_send_ms": self._delta(self.stt_ready_ts_ms, self.send_ts_ms),
            "send_to_first_token_ms": self._delta(self.send_ts_ms, self.first_token_ts_ms),
            "submit_to_ready_ms": self._delta(self.begin_ts_ms, self.ready_ts_ms),
            "wait_to_inject_ms": self._delta(self.ready_ts_ms, self.inject_start_ts_ms),
            "execution_ms": self._delta(self.inject_start_ts_ms, self.exec_done_ts_ms),
            "total_ms": self._delta(self.capture_ts_ms, self.exec_done_ts_ms),
        }


@dataclass
class CommandUpdate:
    """单条 `computer.commands` 流式增量更新。"""

    batch_seq: int
    command_id: str
    op: CommandOp
    command: Dict[str, Any] = field(default_factory=dict)
    delta_text: str = ""
    frame_seq: Optional[int] = None
    display_generation: Optional[int] = None
    timing: Optional[CommandStageTiming] = None


@dataclass
class CommandRecord:
    batch_seq: int
    command_id: str
    state: CommandState = "pending"
    action: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    delta_buffer: List[str] = field(default_factory=list)
    frame_seq: Optional[int] = None
    display_generation: Optional[int] = None
    timing: CommandStageTiming = field(default_factory=CommandStageTiming)
    error: str = ""


@dataclass
class CommandResult:
    """单条 `computer.command.results` 回执（可随下一帧上下文喂回 DeepSeek）。"""

    batch_seq: int
    command_id: str
    ok: bool
    status: str
    action: str = ""
    error: str = ""
    timing_ms: Dict[str, Optional[float]] = field(default_factory=dict)

    def to_payload(self) -> Dict[str, Any]:
        return {
            "type": "computer.command.results",
            "batch_seq": self.batch_seq,
            "command_id": self.command_id,
            "ok": self.ok,
            "status": self.status,
            "action": self.action,
            "error": self.error,
            "timing_ms": self.timing_ms,
        }


class CommandStreamStateMachine:
    """管理 `begin / delta / ready / cancelled` 命令生命周期、栅栏校验与抢占 NACK。"""

    def __init__(
        self,
        *,
        fence: Optional[DisplayFrameFence] = None,
        max_frame_lag: Optional[int] = None,
        on_begin: Optional[Callable[[CommandRecord], None]] = None,
        on_delta: Optional[Callable[[CommandRecord, str], None]] = None,
        on_ready: Optional[Callable[[CommandRecord], Tuple[bool, str]]] = None,
        on_result: Optional[Callable[[CommandResult], None]] = None,
    ) -> None:
        self._fence = fence
        self._max_frame_lag = max_frame_lag
        self._on_begin = on_begin
        self._on_delta = on_delta
        self._on_ready = on_ready
        self._on_result = on_result
        self._lock = threading.Lock()
        self._commands: Dict[str, CommandRecord] = {}
        self._results: List[CommandResult] = []

    @staticmethod
    def _clear_terminal_payload_locked(rec: CommandRecord) -> None:
        if rec.state in ("executed", "failed", "cancelled"):
            rec.payload = {}
            rec.delta_buffer = []

    def _prune_commands_locked(self) -> None:
        if len(self._commands) <= 256:
            return
        overflow = len(self._commands) - 256
        to_drop = [
            cid
            for cid, cmd_rec in self._commands.items()
            if cmd_rec.state in ("executed", "failed", "cancelled")
        ][:overflow]
        for cid in to_drop:
            self._commands.pop(cid, None)
        # 异常流持续发送 begin/delta 不收尾时，继续淘汰最旧的非执行中命令防止内存无限增长
        if len(self._commands) > 256:
            overflow = len(self._commands) - 256
            non_exec = [
                cid
                for cid, cmd_rec in self._commands.items()
                if cmd_rec.state != "executing"
            ][:overflow]
            for cid in non_exec:
                self._commands.pop(cid, None)
        if len(self._commands) > 512:
            overflow = len(self._commands) - 512
            for cid in list(self._commands.keys())[:overflow]:
                self._commands.pop(cid, None)

    def _emit_result(self, rec: CommandRecord, *, ok: bool, status: str, error: str = "") -> CommandResult:
        res = CommandResult(
            batch_seq=rec.batch_seq,
            command_id=rec.command_id,
            ok=ok,
            status=status,
            action=rec.action,
            error=error,
            timing_ms=rec.timing.as_dict(),
        )
        with self._lock:
            self._results.append(res)
            if len(self._results) > 128:
                self._results = self._results[-128:]
            self._clear_terminal_payload_locked(rec)
            self._prune_commands_locked()
        if self._on_result is not None:
            self._on_result(res)
        return res

    def apply(self, update: CommandUpdate) -> Optional[CommandResult]:
        """应用单条 `begin / delta / ready / cancelled` 更新。"""
        op = update.op
        now = now_ms()
        with self._lock:
            rec = self._commands.get(update.command_id)
            if rec is None:
                self._prune_commands_locked()
                rec = CommandRecord(
                    batch_seq=update.batch_seq,
                    command_id=update.command_id,
                    frame_seq=update.frame_seq,
                    display_generation=update.display_generation,
                    timing=update.timing or CommandStageTiming(),
                )
                self._commands[update.command_id] = rec
            if rec.state in ("executing", "executed", "failed", "cancelled"):
                return None

            if update.command:
                rec.payload.update(update.command)
                act = update.command.get("action") or update.command.get("type")
                if act:
                    rec.action = str(act).replace("computer.", "").strip().lower()
            if update.frame_seq is not None:
                rec.frame_seq = update.frame_seq
            if update.display_generation is not None:
                rec.display_generation = update.display_generation

        if op == "begin":
            with self._lock:
                rec.state = "streaming"
                if rec.timing.begin_ts_ms is None:
                    rec.timing.begin_ts_ms = now
            if self._on_begin is not None:
                self._on_begin(rec)
            return None

        if op == "delta":
            if update.delta_text:
                overflow = False
                with self._lock:
                    cur_chars = sum(len(x) for x in rec.delta_buffer)
                    if cur_chars + len(update.delta_text) > 262_144:
                        rec.state = "cancelled"
                        rec.error = "delta_buffer_overflow"
                        self._clear_terminal_payload_locked(rec)
                        overflow = True
                    else:
                        rec.state = "streaming"
                        rec.delta_buffer.append(update.delta_text)
                        if rec.timing.begin_ts_ms is None:
                            rec.timing.begin_ts_ms = now
                if overflow:
                    return self._emit_result(rec, ok=False, status="cancelled", error="delta_buffer_overflow")
                if self._on_delta is not None:
                    self._on_delta(rec, update.delta_text)
            return None

        if op == "cancelled":
            with self._lock:
                rec.state = "cancelled"
                err = str((update.command or {}).get("reason") or "cancelled") if isinstance(update.command, dict) else "cancelled"
                rec.error = err
                self._clear_terminal_payload_locked(rec)
            return self._emit_result(rec, ok=False, status="cancelled", error=err)

        if op == "ready":
            with self._lock:
                if rec.state in ("executing", "executed", "failed", "cancelled"):
                    return None
                rec.state = "executing"
                rec.timing.ready_ts_ms = now
                if rec.delta_buffer and "text" not in rec.payload and rec.action == "type":
                    rec.payload["text"] = "".join(rec.delta_buffer)
            if self._fence is not None:
                valid, fence_err = self._fence.validate(
                    frame_seq=rec.frame_seq,
                    display_generation=rec.display_generation,
                    max_frame_lag=self._max_frame_lag,
                )
                if not valid:
                    with self._lock:
                        rec.state = "cancelled"
                        rec.error = fence_err
                        self._clear_terminal_payload_locked(rec)
                    return self._emit_result(rec, ok=False, status="stale_display", error=fence_err)

            with self._lock:
                rec.timing.inject_start_ts_ms = now_ms()
            ok, msg = (True, "")
            if self._on_ready is not None:
                ok, msg = self._on_ready(rec)
            with self._lock:
                rec.timing.exec_done_ts_ms = now_ms()
                if rec.state == "cancelled":
                    self._clear_terminal_payload_locked(rec)
                    return None
                rec.state = "executed" if ok else "failed"
                rec.error = "" if ok else str(msg or "execution_failed")
                self._clear_terminal_payload_locked(rec)
            return self._emit_result(rec, ok=ok, status=rec.state, error=rec.error)

        return None

    def begin_execution(
        self,
        command_id: str,
        *,
        batch_seq: int = 0,
        command: Optional[Dict[str, Any]] = None,
        frame_seq: Optional[int] = None,
        display_generation: Optional[int] = None,
    ) -> Optional[CommandResult]:
        """将命令迁入独占 `executing` 状态并校验 display_fence；仅在失败时返回结果。"""
        now = now_ms()
        with self._lock:
            rec = self._commands.get(command_id)
            if rec is None:
                self._prune_commands_locked()
                rec = CommandRecord(
                    batch_seq=batch_seq,
                    command_id=command_id,
                    frame_seq=frame_seq,
                    display_generation=display_generation,
                    timing=CommandStageTiming(),
                )
                self._commands[command_id] = rec
            if rec.state in ("executing", "executed", "failed", "cancelled"):
                return CommandResult(
                    batch_seq=rec.batch_seq,
                    command_id=rec.command_id,
                    ok=False,
                    status="cancelled",
                    action=rec.action,
                    error="command_already_dispatched",
                    timing_ms=rec.timing.as_dict(),
                )
            if command:
                rec.payload.update(command)
                act = command.get("action") or command.get("type")
                if act:
                    rec.action = str(act).replace("computer.", "").strip().lower()
            if frame_seq is not None:
                rec.frame_seq = frame_seq
            if display_generation is not None:
                rec.display_generation = display_generation
            rec.state = "executing"
            rec.timing.ready_ts_ms = now
        if self._fence is not None:
            valid, fence_err = self._fence.validate(
                frame_seq=rec.frame_seq,
                display_generation=rec.display_generation,
                max_frame_lag=self._max_frame_lag,
            )
            if not valid:
                with self._lock:
                    rec.state = "cancelled"
                    rec.error = fence_err
                return self._emit_result(rec, ok=False, status="stale_display", error=fence_err)
        with self._lock:
            if rec.state == "cancelled":
                return CommandResult(
                    batch_seq=rec.batch_seq,
                    command_id=rec.command_id,
                    ok=False,
                    status="cancelled",
                    action=rec.action,
                    error=rec.error or "cancelled",
                    timing_ms=rec.timing.as_dict(),
                )
            rec.timing.inject_start_ts_ms = now_ms()
        return None

    def finish_execution(
        self,
        command_id: str,
        *,
        ok: bool,
        status: str = "",
        error: str = "",
    ) -> Optional[CommandResult]:
        """在实际执行返回后落定命令终态，避免执行前提前标记 executed。"""
        with self._lock:
            rec = self._commands.get(command_id)
            if rec is None or rec.state in ("executed", "failed", "cancelled"):
                return None
            rec.timing.exec_done_ts_ms = now_ms()
            final_status: CommandState
            if ok:
                final_status = "executed"
            elif status in ("cancelled", "stale_display"):
                final_status = "cancelled"
            else:
                final_status = "failed"
            rec.state = final_status
            rec.error = "" if ok else str(error or status or "execution_failed")
        return self._emit_result(rec, ok=ok, status=final_status, error=rec.error)

    def nack(self, reason: str = "user_interrupted") -> Dict[str, Any]:
        """物理抢占 NACK：立即作废所有未执行或执行中的命令并生成 `computer.input.nack` 载荷。"""
        cancelled_ids: List[str] = []
        to_emit: List[CommandRecord] = []
        with self._lock:
            for cid, rec in self._commands.items():
                if rec.state in ("pending", "streaming", "ready", "executing"):
                    rec.state = "cancelled"
                    rec.error = reason
                    cancelled_ids.append(cid)
                    to_emit.append(rec)
        for rec in to_emit:
            self._emit_result(rec, ok=False, status="cancelled", error=reason)
        return {
            "type": "computer.input.nack",
            "reason": str(reason or "user_interrupted"),
            "cancelled_command_ids": cancelled_ids,
            "cancelled_count": len(cancelled_ids),
            "timestamp_ms": now_ms(),
        }

    def recent_results(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._lock:
            return [r.to_payload() for r in self._results[-max(1, int(limit)):]]


def parse_ndjson_line_to_updates(
    line: str,
    *,
    batch_seq: int,
    command_id: str,
    frame_seq: Optional[int] = None,
    display_generation: Optional[int] = None,
    timing: Optional[CommandStageTiming] = None,
) -> List[CommandUpdate]:
    """将单行 DeepSeek 流式 NDJSON 动作转为 `begin` → (`delta`) → `ready` 更新序列。"""
    raw = (line or "").strip()
    if not raw or raw.startswith("```"):
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    if "op" in data and data["op"] in ("begin", "delta", "ready", "cancelled"):
        raw_cmd = data.get("command")
        cmd_dict = dict(raw_cmd) if isinstance(raw_cmd, dict) else {}
        raw_bs = data.get("batch_seq", batch_seq)
        try:
            bs_val = int(raw_bs) if not isinstance(raw_bs, bool) else batch_seq
        except (TypeError, ValueError):
            bs_val = batch_seq
        return [
            CommandUpdate(
                batch_seq=bs_val,
                command_id=str(data.get("command_id", command_id)),
                op=data["op"],
                command=cmd_dict,
                delta_text=str(data.get("delta_text") or data.get("delta") or ""),
                frame_seq=data.get("frame_seq", frame_seq),
                display_generation=data.get("display_generation", display_generation),
                timing=timing,
            )
        ]

    updates = [
        CommandUpdate(
            batch_seq=batch_seq,
            command_id=command_id,
            op="begin",
            command=dict(data),
            frame_seq=frame_seq,
            display_generation=display_generation,
            timing=timing,
        )
    ]
    if str(data.get("action") or "").lower() == "type" and isinstance(data.get("text"), str) and data["text"]:
        updates.append(
            CommandUpdate(
                batch_seq=batch_seq,
                command_id=command_id,
                op="delta",
                delta_text=data["text"],
                frame_seq=frame_seq,
                display_generation=display_generation,
            )
        )
    updates.append(
        CommandUpdate(
            batch_seq=batch_seq,
            command_id=command_id,
            op="ready",
            command=dict(data),
            frame_seq=frame_seq,
            display_generation=display_generation,
        )
    )
    return updates
