"""持久化桌面双格式记忆系统（`history.txt` + 结构化 `events.jsonl` + `frames/` 历史截图）。

完整移植自 MiG-NJU/MiniSkydive (`src/skydive_agent/context/history_store.py`, Apache-2.0)，适配 Cortex：
- 按时间顺序毫秒级落盘每一帧关键截图（`frames/seq_XXXX_*.jpg`）、用户输入/语音指令、Fast 执行动作、
  Slow 反思决策、KV 窗口淘汰与历史回溯记录；
- `build_startup_digest()`：重启后自动生成跨会话桌面记忆摘要注入 `SharedKVCacheMemory` 开局前缀；
- `session_index()`：给 Slow 反思器提供当前已归档时间范围、条目数、截图数与最近目标索引；
- `parse_recall_directive()` & `recall_window()`：支持按时间段（`HH:MM:SS HH:MM:SS` / `last 5m` / `yesterday`）、
  条目范围（`turns 1-5`）、帧号范围（`seq 2-8`）及关键词回溯，同时返回文字日志与均匀抽样的历史截图。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from modules.desktop_pet.skydive_runtime.kv_memory import KVScreenFrame, ReflectionDecision, format_ts

_LINE_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\]")
_SCREENSHOT_RE = re.compile(r"\[SCREENSHOT:([^\]]+)\]\s+seq=(\d+)\s+size=(\d+)x(\d+)\s+file=(\S+)")
_FULL_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_ONLY_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?$")
_REL_DUR_RE = re.compile(
    r"^(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$",
    re.IGNORECASE,
)
_INT_RANGE_RE = re.compile(r"^(\d+)\s*(?:-|\.\.)\s*(\d+)$")


def _full_ts(ts: Optional[float] = None) -> str:
    t = time.time() if ts is None else float(ts)
    dt = datetime.fromtimestamp(t)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{int(dt.microsecond / 1000):03d}"


def default_skydive_memory_dir() -> Path:
    env = (os.environ.get("SKYDIVE_MEMORY_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".cortex" / "skydive_memory"


@dataclass
class HistoryRecallResult:
    start_ts_str: str
    end_ts_str: str
    keyword: str = ""
    lines: List[str] = field(default_factory=list)
    frames: List[KVScreenFrame] = field(default_factory=list)
    total_matched_lines: int = 0
    total_matched_frames: int = 0
    range_desc: str = ""

    def format_text(self, max_chars: int = 3800) -> str:
        scope = self.range_desc or f"{self.start_ts_str} .. {self.end_ts_str}"
        header = (
            f"Window: {scope}"
            + (f" | filter={self.keyword!r}" if self.keyword else "")
            + f" | matched_lines={self.total_matched_lines} | attached_screenshots={len(self.frames)}/{self.total_matched_frames}"
        )
        if not self.lines:
            return header + "\n(No archived events found in this range.)"
        body_lines: List[str] = []
        used = len(header) + 1
        for ln in self.lines:
            if used + len(ln) + 1 > max_chars:
                body_lines.append("... (truncated; narrow the time/turn range)")
                break
            body_lines.append(ln)
            used += len(ln) + 1
        if self.frames:
            frame_list = ", ".join(f"seq={f.seq}@{f.ts_str}({f.width}x{f.height})" for f in self.frames)
            body_lines.append(f"[Attached recalled screenshots in chronological order: {frame_list}]")
        return header + "\n" + "\n".join(body_lines)


def _parse_ts_str(raw: str, *, default_date: Optional[datetime] = None) -> Optional[datetime]:
    s = raw.strip().replace("T", " ")
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_parse_ts_str] 忽略 ValueError: %s", _exc)
    base = default_date or datetime.now()
    for fmt in ("%H:%M:%S.%f", "%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(s, fmt)
            return base.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=t.microsecond)
        except ValueError as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_parse_ts_str] 忽略 ValueError: %s", _exc)
    return None


def _parse_relative_seconds(tok: str) -> Optional[float]:
    m = _REL_DUR_RE.match(tok.strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("d"):
        return val * 86400.0
    if unit.startswith("h"):
        return val * 3600.0
    if unit.startswith("m"):
        return val * 60.0
    return val


def _sample_evenly(items: List[KVScreenFrame], max_items: int) -> List[KVScreenFrame]:
    if max_items <= 0 or len(items) <= max_items:
        return items[: max(0, max_items)]
    if max_items == 1:
        return [items[-1]]
    n = len(items)
    indices = [round(i * (n - 1) / (max_items - 1)) for i in range(max_items)]
    seen: set[int] = set()
    out: List[KVScreenFrame] = []
    for idx in indices:
        if idx not in seen:
            seen.add(idx)
            out.append(items[idx])
    return out


def parse_recall_directive(plan: str) -> Optional[Dict[str, Any]]:
    """解析 Slow 反思器 `next_action_plan` 中的 `recall_history` / `search_history` 指令。"""
    text = (plan or "").strip()
    if not text:
        return None
    first_line = text.splitlines()[0].strip()
    m = re.match(r"^(?:recall_history|search_history)\b(.*)$", first_line, re.IGNORECASE)
    if not m:
        return None
    rest = m.group(1).strip()
    base_res: Dict[str, Any] = {
        "start": None,
        "end": None,
        "last_seconds": None,
        "keyword": "",
        "range_kind": None,
        "range_start": None,
        "range_end": None,
    }
    if not rest:
        return {**base_res, "last_seconds": 300.0}
    try:
        tokens = shlex.split(rest)
    except ValueError:
        tokens = rest.split()
    if not tokens:
        return {**base_res, "last_seconds": 300.0}

    if tokens[0].lower() in ("turn", "turns", "entry", "entries", "step", "steps", "seq", "frames") and len(tokens) >= 2:
        rk = "seq" if tokens[0].lower() in ("seq", "frames") else "entries"
        m_rng = _INT_RANGE_RE.match(tokens[1])
        if m_rng:
            a, b = int(m_rng.group(1)), int(m_rng.group(2))
            return {**base_res, "range_kind": rk, "range_start": min(a, b), "range_end": max(a, b), "keyword": " ".join(tokens[2:]).strip()}
        if tokens[1].isascii() and tokens[1].isdigit():
            a = int(tokens[1])
            idx_next = 2
            if idx_next < len(tokens) and tokens[idx_next].lower() in ("to", "~", "-", ".."):
                idx_next += 1
            if idx_next < len(tokens) and tokens[idx_next].isascii() and tokens[idx_next].isdigit():
                b = int(tokens[idx_next])
                return {**base_res, "range_kind": rk, "range_start": min(a, b), "range_end": max(a, b), "keyword": " ".join(tokens[idx_next + 1 :]).strip()}
            return {**base_res, "range_kind": rk, "range_start": a, "range_end": a, "keyword": " ".join(tokens[2:]).strip()}

    expanded: List[str] = []
    for tok in tokens:
        if ".." in tok and not tok.startswith(".."):
            parts = [p for p in tok.split("..", 1) if p]
            if len(parts) == 2 and _TIME_ONLY_RE.match(parts[0]) and _TIME_ONLY_RE.match(parts[1]):
                expanded.extend(parts)
                continue
        if "-" in tok and not re.match(r"^\d{4}-\d{2}-\d{2}", tok):
            parts = [p for p in tok.split("-", 1) if p]
            if len(parts) == 2 and _TIME_ONLY_RE.match(parts[0]) and _TIME_ONLY_RE.match(parts[1]):
                expanded.extend(parts)
                continue
        expanded.append(tok)

    cleaned: List[str] = []
    i = 0
    while i < len(expanded):
        tok = expanded[i]
        if re.match(r"^\d{4}-\d{2}-\d{2}$", tok) and i + 1 < len(expanded) and _TIME_ONLY_RE.match(expanded[i + 1]):
            cleaned.append(f"{tok} {expanded[i + 1]}")
            i += 2
            continue
        if tok.lower() in ("to", "~", "->", "—", "–") and cleaned:
            i += 1
            continue
        cleaned.append(tok)
        i += 1

    if cleaned and cleaned[0].lower() == "last" and len(cleaned) >= 2:
        secs = _parse_relative_seconds(cleaned[1])
        if secs is not None:
            return {**base_res, "last_seconds": secs, "keyword": " ".join(cleaned[2:]).strip()}
        if len(cleaned) >= 3:
            secs = _parse_relative_seconds(cleaned[1] + cleaned[2])
            if secs is not None:
                return {**base_res, "last_seconds": secs, "keyword": " ".join(cleaned[3:]).strip()}

    if cleaned and cleaned[0].lower() in ("yesterday", "昨天", "today", "今天"):
        day_dt = datetime.now() - (timedelta(days=1) if cleaned[0].lower() in ("yesterday", "昨天") else timedelta(days=0))
        day_s = day_dt.strftime("%Y-%m-%d")
        return {**base_res, "start": f"{day_s} 00:00:00", "end": f"{day_s} 23:59:59", "keyword": " ".join(cleaned[1:]).strip()}

    def _is_ts(s: str) -> bool:
        return bool(_FULL_DT_RE.match(s) or _DATE_ONLY_RE.match(s) or _TIME_ONLY_RE.match(s))

    if cleaned and _is_ts(cleaned[0]):
        start_val = cleaned[0]
        end_val: Optional[str]
        if len(cleaned) >= 2 and _is_ts(cleaned[1]):
            end_val = cleaned[1]
            kw = " ".join(cleaned[2:]).strip()
        else:
            end_val = start_val if _DATE_ONLY_RE.match(start_val) else None
            kw = " ".join(cleaned[1:]).strip()
        return {**base_res, "start": start_val, "end": end_val, "keyword": kw}

    if cleaned:
        secs = _parse_relative_seconds(cleaned[0])
        if secs is not None:
            return {**base_res, "last_seconds": secs, "keyword": " ".join(cleaned[1:]).strip()}

    return {**base_res, "keyword": " ".join(cleaned).strip()}


class SkydiveHistoryStore:
    """7×24 持久化电脑桌面记忆库（`history.txt` + `events.jsonl` + `frames/`）。"""

    def __init__(
        self,
        runs_dir: Optional[str | Path] = None,
        session_id: Optional[str] = None,
        *,
        include_legacy_sessions: bool = True,
        read_only: bool = False,
        max_frames: int = 300,
    ):
        import threading as _threading

        raw_sid = (session_id or "desktop_main").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_sid):
            raise ValueError(f"非法的 session_id: {raw_sid!r}")
        self.session_id = raw_sid
        self.include_legacy_sessions = include_legacy_sessions
        self.read_only = bool(read_only)
        self.max_frames = max(10, int(max_frames))
        self._io_lock = _threading.RLock()
        base_runs = (Path(runs_dir).expanduser() if runs_dir is not None else default_skydive_memory_dir()).resolve()
        self.runs_root = base_runs
        self.session_dir = (base_runs / self.session_id).resolve()
        if self.session_dir != base_runs:
            self.session_dir.relative_to(base_runs)
        self.frames_dir = self.session_dir / "frames"
        self.history_path = self.session_dir / "history.txt"
        self.events_path = self.session_dir / "events.jsonl"
        self._event_seq = 0
        self._entry_cache: Dict[str, Tuple[int, int, List[Tuple[datetime, List[str], Path]]]] = {}
        self.last_frame_seq: int = 0
        if not self.read_only:
            self.frames_dir.mkdir(parents=True, exist_ok=True)
            for _d in (self.runs_root, self.session_dir, self.frames_dir):
                try:
                    os.chmod(_d, 0o700)
                except OSError:
                    pass
            if not self.history_path.exists():
                self._append_line(f"=== SKYDIVE-MEMORY SESSION {self.session_id} STARTED AT {_full_ts()} ===")
            else:
                self.last_frame_seq = self._scan_max_frame_seq(self.history_path)
                self._event_seq = self._scan_max_event_idx(self.events_path)
                self._append_line(f"=== SKYDIVE-MEMORY SESSION {self.session_id} RESUMED AT {_full_ts()} ===")
        elif self.history_path.exists():
            self.last_frame_seq = self._scan_max_frame_seq(self.history_path)
            self._event_seq = self._scan_max_event_idx(self.events_path)

    @staticmethod
    def _scan_max_event_idx(path: Path) -> int:
        if not path.is_file():
            return 0
        max_idx = 0
        try:
            with path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 16384), os.SEEK_SET)
                tail = fh.read().decode("utf-8", errors="replace").splitlines()
            for ln in reversed(tail):
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rec = json.loads(ln)
                    if isinstance(rec, dict):
                        val = int(rec.get("idx") or 0)
                        if val > max_idx:
                            max_idx = val
                            break
                except (ValueError, TypeError):
                    continue
        except OSError:
            pass
        return max_idx

    @staticmethod
    def _scan_max_frame_seq(path: Path) -> int:
        max_seq = 0
        try:
            for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
                m = _SCREENSHOT_RE.search(ln)
                if m:
                    s = int(m.group(2))
                    if s > max_seq:
                        max_seq = s
        except OSError as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_scan_max_frame_seq] 忽略 OSError: %s", _exc)
        return max_seq

    def _chmod_private(self, path: Path) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _prune_old_frames_locked(self) -> None:
        try:
            files = sorted(
                (p for p in self.frames_dir.iterdir() if p.is_file() and p.name.startswith("seq_")),
                key=lambda p: p.name,
            )
            excess = len(files) - self.max_frames
            if excess > 0:
                for p in files[:excess]:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def _append_line(self, line: str) -> None:
        if self.read_only:
            return
        with self._io_lock:
            is_new = not self.history_path.exists()
            with self.history_path.open("a", encoding="utf-8") as fh:
                fh.write(line.rstrip("\n") + "\n")
            if is_new:
                self._chmod_private(self.history_path)

    def _append_event(self, kind: str, *, ts: Optional[float] = None, **fields: Any) -> None:
        if self.read_only:
            return
        with self._io_lock:
            self._event_seq += 1
            t = ts if ts is not None else time.time()
            rec = {
                "idx": self._event_seq,
                "ts": round(t, 3),
                "ts_str": _full_ts(t),
                "kind": kind,
                **fields,
            }
            is_new = not self.events_path.exists()
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if is_new:
                self._chmod_private(self.events_path)

    def save_frame(self, frame: KVScreenFrame, *, label: str = "frame") -> KVScreenFrame:
        if self.read_only or not frame.jpeg_bytes:
            return frame
        with self._io_lock:
            if frame.seq <= self.last_frame_seq:
                seq = self.last_frame_seq + 1
            else:
                seq = frame.seq
            self.last_frame_seq = seq
            stamp = datetime.fromtimestamp(frame.ts).strftime("%Y%m%d_%H%M%S_%f")[:-3]
            ext = "png" if "png" in frame.mime_type.lower() else "jpg"
            safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)[:32] or "frame"
            fname = f"seq_{seq:04d}_{safe_label}_{stamp}.{ext}"
            fpath = self.frames_dir / fname
            tmp_path = self.frames_dir / f".{fname}.tmp.{os.getpid()}"
            tmp_path.write_bytes(frame.jpeg_bytes)
            self._chmod_private(tmp_path)
            os.replace(tmp_path, fpath)
            self._prune_old_frames_locked()
            rel = f"frames/{fname}"
            self._append_line(
                f"[{_full_ts(frame.ts)}] [SCREENSHOT:{safe_label}] seq={seq} size={frame.width}x{frame.height} file={rel}"
            )
            self._append_event(
                "screenshot",
                ts=frame.ts,
                label=safe_label,
                seq=seq,
                width=frame.width,
                height=frame.height,
                app=frame.app,
                title=frame.title,
                file=rel,
            )
        return KVScreenFrame(
            jpeg_bytes=frame.jpeg_bytes,
            width=frame.width,
            height=frame.height,
            seq=seq,
            ts=frame.ts,
            mime_type=frame.mime_type,
            app=frame.app,
            title=frame.title,
        )

    def log_user_input(self, text: str, *, source: str = "dock", ts: Optional[float] = None) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        self._append_line(f"[{_full_ts(ts)}] [USER:{source}] {clean}")
        self._append_event("user_input", ts=ts, source=source, text=clean)

    @staticmethod
    def _sanitize_params_for_log(action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        safe = dict(params or {})
        act = action.strip().lower()
        if act in ("type", "type_text", "input", "paste") and isinstance(safe.get("text"), str):
            safe["text"] = f"[REDACTED len={len(safe['text'])}]"
        return safe

    def log_action(
        self,
        step: int,
        *,
        action: str,
        params: Dict[str, Any],
        reason: str,
        ok: bool,
        executor: str,
        elapsed_ms: float = 0.0,
        ttft_ms: Optional[float] = None,
        detail: str = "",
    ) -> None:
        ttft = f" ttft={ttft_ms:.1f}ms" if ttft_ms is not None else ""
        status = "OK" if ok else "ERR"
        safe_params = self._sanitize_params_for_log(action, params)
        safe_reason = (reason or "").replace("\r", " ").replace("\n", " ")
        safe_detail = (detail or "").replace("\r", " ").replace("\n", " ")[:140]
        detail_suffix = f" | {safe_detail}" if safe_detail else ""
        combined = (
            f"[{_full_ts()}] [FAST_ACTION step={step}{ttft}]\n"
            f"  - [{format_ts()}] {action} {json.dumps(safe_params, ensure_ascii=False)} ({safe_reason}) -> {status} [{executor}] ({elapsed_ms:.1f}ms){detail_suffix}"
        )
        with self._io_lock:
            self._append_line(combined)
            self._append_event(
                "fast_action",
                step=step,
                action=action,
                params=safe_params,
                reason=safe_reason,
                ok=ok,
                executor=executor,
                elapsed_ms=round(elapsed_ms, 1),
                ttft_ms=round(ttft_ms, 1) if ttft_ms is not None else None,
                detail=safe_detail[:200],
            )

    def log_reflection(
        self,
        step: int,
        decision: ReflectionDecision,
        *,
        elapsed_ms: float = 0.0,
        reasoning_preview: str = "",
    ) -> None:
        payload = json.dumps(decision.to_dict(), ensure_ascii=False)
        self._append_line(f"[{_full_ts()}] [LOW_THINK_REFLECT step={step} {elapsed_ms:.1f}ms] {payload}")
        if reasoning_preview:
            self._append_line(f"  - low_think_summary: {reasoning_preview.replace(chr(10), ' ').strip()[:240]}")
        self._append_event(
            "reflection",
            step=step,
            elapsed_ms=round(elapsed_ms, 1),
            decision=decision.to_dict(),
        )

    def log_recall(self, res: HistoryRecallResult) -> None:
        scope = res.range_desc or f"{res.start_ts_str}..{res.end_ts_str}"
        self._append_line(
            f"[{_full_ts()}] [HISTORY_RECALL] range={scope} lines={res.total_matched_lines} frames={len(res.frames)}/{res.total_matched_frames}"
        )
        self._append_event(
            "recall",
            range=scope,
            keyword=res.keyword,
            matched_lines=res.total_matched_lines,
            attached_frames=len(res.frames),
        )

    def _parse_entries_from_file(self, path: Path, owner_dir: Path) -> List[Tuple[datetime, List[str], Path]]:
        if not path.is_file():
            return []
        try:
            st = path.stat()
        except OSError:
            return []
        key = str(path)
        cached = self._entry_cache.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]

        entries: List[Tuple[datetime, List[str], Path]] = []
        current_dt: Optional[datetime] = None
        current_lines: List[str] = []
        try:
            raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for ln in raw_lines:
            m = _LINE_TS_RE.match(ln)
            if m:
                dt = _parse_ts_str(m.group(1))
                if dt is not None:
                    if current_dt is not None and current_lines:
                        entries.append((current_dt, current_lines, owner_dir))
                    current_dt = dt
                    current_lines = [ln]
                    continue
            if ln.startswith("  ") and current_dt is not None:
                current_lines.append(ln)
        if current_dt is not None and current_lines:
            entries.append((current_dt, current_lines, owner_dir))
        self._entry_cache[key] = (st.st_mtime_ns, st.st_size, entries)
        return entries

    def _all_entries(self, *, max_legacy_sessions: int = 20) -> List[Tuple[datetime, List[str], Path]]:
        if not self.include_legacy_sessions or not self.runs_root.is_dir():
            return self._parse_entries_from_file(self.history_path, self.session_dir)
        candidates: List[Tuple[int, Path, Path]] = []
        self_resolved = self.history_path.resolve()
        try:
            for child in self.runs_root.iterdir():
                if not child.is_dir():
                    continue
                hp = child / "history.txt"
                if not hp.is_file() or hp.resolve() == self_resolved:
                    continue
                try:
                    st = hp.stat()
                except OSError:
                    continue
                if st.st_size <= 96:
                    continue
                candidates.append((st.st_mtime_ns, hp, child))
        except OSError as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[_all_entries] 忽略 OSError: %s", _exc)
        candidates.sort(key=lambda x: x[0], reverse=True)
        merged: List[Tuple[datetime, List[str], Path]] = []
        for _mt, hp, owner_dir in candidates[:max_legacy_sessions]:
            merged.extend(self._parse_entries_from_file(hp, owner_dir))
        merged.extend(self._parse_entries_from_file(self.history_path, self.session_dir))
        merged.sort(key=lambda x: x[0])
        return merged

    def build_startup_digest(self, *, max_turns: int = 12, max_chars: int = 2200) -> str:
        """构建跨重启桌面历史摘要，供会话启动时自动加载进 SharedKVCacheMemory。"""
        entries = self._all_entries()
        if not entries:
            return ""
        start_s = entries[0][0].strftime("%Y-%m-%d %H:%M:%S")
        end_s = entries[-1][0].strftime("%Y-%m-%d %H:%M:%S")
        n_frames = sum(1 for _dt, blk, _o in entries if "[SCREENSHOT:" in blk[0])
        snippets: List[str] = []
        last_user_idx = -1
        for dt, blk, _o in entries:
            head = blk[0]
            ts_short = dt.strftime("%Y-%m-%d %H:%M:%S")
            if "[USER:voice_partial]" in head:
                continue
            if "[USER:" in head:
                goal_txt = head.split("]", 2)[-1].replace("\r", " ").replace("\n", " ").strip()
                goal_txt = re.sub(r"\[(?:MODE:|TASK CHECKLIST|PERSISTENT COMPUTER MEMORY)", "(", goal_txt)[:110]
                if goal_txt:
                    snippets.append(f"- [{ts_short}] User: {goal_txt}")
                    last_user_idx = len(snippets) - 1
            elif "[FAST_ACTION" in head and last_user_idx >= 0 and " -> " not in snippets[last_user_idx]:
                acts = []
                for sub in blk[1:]:
                    if "-> OK" not in sub:
                        continue
                    raw_act = sub.split("]", 1)[-1].rsplit("-> OK", 1)[0].strip()
                    # 彻底剔除跨会话已过期的历史像素坐标（含嵌套 JSON 与纯文本 (x, y) 形式）
                    sanitized = re.sub(r"\{.*\}", "", raw_act)
                    sanitized = re.sub(r"\(\s*\d+\s*,\s*\d+\s*\)", "", sanitized)
                    sanitized = re.sub(r"\[(?:MODE:|TASK CHECKLIST|PERSISTENT COMPUTER MEMORY)", "(", sanitized)
                    sanitized = re.sub(r"\s+", " ", sanitized).strip()[:60]
                    if sanitized:
                        acts.append(sanitized)
                if acts:
                    snippets[last_user_idx] += f" -> Actions: {', '.join(acts[:2])}"
        if not snippets:
            return ""
        header = (
            f"[PERSISTENT COMPUTER MEMORY — PRIOR SESSIONS]\n"
            f"Archived timeline: {start_s} .. {end_s} (entries={len(entries)}, screenshots={n_frames})\n"
            f"Recent desktop interactions:"
        )
        footer = (
            "(Historical pixel coordinates are omitted because Dock/window layout may change; "
            "always localize from the current screenshot. Use `recall_history` for archived logs.)"
        )
        out = [header]
        used = len(header) + len(footer) + 2
        kept: List[str] = []
        for item in reversed(snippets[-max_turns:]):
            if used + len(item) + 1 > max_chars:
                break
            kept.append(item)
            used += len(item) + 1
        out.extend(reversed(kept))
        out.append(footer)
        return "\n".join(out)

    def session_index(self, max_user_items: int = 6) -> str:
        entries = self._all_entries()
        if not entries:
            return ""
        start_s = entries[0][0].strftime("%Y-%m-%d %H:%M:%S")
        end_s = entries[-1][0].strftime("%Y-%m-%d %H:%M:%S")
        n_frames = sum(1 for _dt, blk, _o in entries if "[SCREENSHOT:" in blk[0])
        user_items: List[str] = []
        for idx, (dt, blk, _o) in enumerate(entries, start=1):
            if "[USER:" in blk[0] and "[USER:voice_partial]" not in blk[0]:
                snippet = blk[0].split("]", 2)[-1].strip()[:60]
                user_items.append(f"#{idx}@{dt.strftime('%m-%d %H:%M:%S')}:{snippet}")
        tail_users = " ; ".join(user_items[-max_user_items:])
        summary = f"Archived memory (`{self.session_dir}`): time={start_s}..{end_s}, entries=1..{len(entries)}, screenshots={n_frames}."
        if tail_users:
            summary += f" Recent goals: {tail_users}"
        return summary

    def _load_frame_from_line(self, dt: datetime, line: str, *, owner_dir: Optional[Path] = None) -> Optional[KVScreenFrame]:
        m = _SCREENSHOT_RE.search(line)
        if not m:
            return None
        seq, w, h, rel = int(m.group(2)), int(m.group(3)), int(m.group(4)), m.group(5)
        base_dir = owner_dir or self.session_dir
        fpath = (base_dir / rel).resolve()
        try:
            fpath.relative_to(base_dir.resolve())
        except ValueError:
            return None
        if not fpath.is_file():
            return None
        try:
            raw = fpath.read_bytes()
        except OSError:
            return None
        mime = "image/png" if fpath.suffix.lower() == ".png" else "image/jpeg"
        return KVScreenFrame(jpeg_bytes=raw, width=w, height=h, seq=seq, ts=dt.timestamp(), mime_type=mime)

    def recall_window(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        *,
        last_seconds: Optional[float] = None,
        keyword: str = "",
        range_kind: Optional[str] = None,
        range_start: Optional[int] = None,
        range_end: Optional[int] = None,
        max_lines: int = 80,
        max_images: int = 4,
    ) -> HistoryRecallResult:
        entries = self._all_entries()
        if not entries:
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return HistoryRecallResult(start_ts_str=start or now_s, end_ts_str=end or now_s, keyword=keyword)

        range_desc = ""
        if range_kind == "entries" and range_start is not None and range_end is not None:
            lo = max(1, range_start)
            hi = min(len(entries), range_end)
            in_window = entries[lo - 1 : hi]
            start_dt = in_window[0][0] if in_window else entries[0][0]
            end_dt = in_window[-1][0] if in_window else entries[-1][0]
            range_desc = f"entries #{lo}..#{hi} ({start_dt.strftime('%H:%M:%S')}..{end_dt.strftime('%H:%M:%S')})"
        elif range_kind == "seq" and range_start is not None and range_end is not None:
            seq_dts = []
            for dt, blk, _o in entries:
                m = _SCREENSHOT_RE.search(blk[0])
                if m and range_start <= int(m.group(2)) <= range_end:
                    seq_dts.append(dt)
            if seq_dts:
                start_dt = seq_dts[0] - timedelta(seconds=1)
                end_dt = seq_dts[-1] + timedelta(seconds=1)
                in_window = [(dt, blk, o) for dt, blk, o in entries if start_dt <= dt <= end_dt]
            else:
                start_dt, end_dt, in_window = entries[0][0], entries[-1][0], []
            range_desc = f"frame seq {range_start}..{range_end}"
        else:
            ref_date = entries[-1][0]
            start_dt = None
            end_dt = None
            if last_seconds is not None:
                if last_seconds <= 0:
                    start_dt, end_dt = entries[-1][0], entries[-1][0]
                    in_window = []
                else:
                    end_dt = entries[-1][0]
                    start_dt = end_dt - timedelta(seconds=last_seconds)
                    in_window = [(dt, blk, o) for dt, blk, o in entries if start_dt <= dt <= end_dt]
            else:
                if start:
                    start_dt = _parse_ts_str(start, default_date=ref_date)
                if end:
                    end_dt = _parse_ts_str(end, default_date=ref_date)
                    if end_dt is not None and "." not in end:
                        if _DATE_ONLY_RE.match(end.strip()):
                            end_dt = end_dt + timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)
                        elif len(end.strip().split(":")) == 2:
                            end_dt = end_dt + timedelta(seconds=59, microseconds=999999)
                        else:
                            end_dt = end_dt + timedelta(microseconds=999999)
                if (start and start_dt is None) or (end and end_dt is None):
                    return HistoryRecallResult(start_ts_str=start or "", end_ts_str=end or "", keyword=keyword, range_desc="invalid_time_range")
                if start_dt is not None and end_dt is None:
                    end_dt = entries[-1][0]
                if start_dt is None and end_dt is not None:
                    start_dt = entries[0][0]
                if start_dt is None and end_dt is None:
                    start_dt, end_dt = entries[0][0], entries[-1][0]
                # 支持跨午夜纯时间窗（如 23:55 00:05）：把 end_dt 顺延 1 天
                if (
                    start_dt is not None
                    and end_dt is not None
                    and start_dt > end_dt
                    and start
                    and end
                    and _TIME_ONLY_RE.match(start.strip())
                    and _TIME_ONLY_RE.match(end.strip())
                ):
                    end_dt = end_dt + timedelta(days=1)
                elif start_dt is not None and end_dt is not None and start_dt > end_dt:
                    start_dt, end_dt = end_dt, start_dt
                assert start_dt is not None and end_dt is not None
                in_window = [(dt, blk, o) for dt, blk, o in entries if start_dt <= dt <= end_dt]

        kw = keyword.strip().lower()
        kw_tokens = [tok for tok in kw.split() if tok] if kw else []
        if kw_tokens:
            matched_idx: set[int] = set()
            for idx, (_dt, blk, _o) in enumerate(in_window):
                joined = "\n".join(blk).lower()
                if all(tok in joined for tok in kw_tokens):
                    matched_idx.add(idx)
            if not matched_idx and len(kw_tokens) > 1:
                for idx, (_dt, blk, _o) in enumerate(in_window):
                    joined = "\n".join(blk).lower()
                    if any(tok in joined for tok in kw_tokens):
                        matched_idx.add(idx)
            expanded_idx = set(matched_idx)
            for idx in matched_idx:
                for nb in (idx - 1, idx + 1):
                    if 0 <= nb < len(in_window) and "[SCREENSHOT:" in in_window[nb][1][0]:
                        expanded_idx.add(nb)
            selected = [in_window[i] for i in sorted(expanded_idx)]
        else:
            selected = in_window

        all_lines: List[str] = []
        all_frames: List[KVScreenFrame] = []
        for dt, blk, owner_dir in selected:
            if "[HISTORY_RECALL]" in blk[0]:
                continue
            all_lines.extend(blk)
            if "[SCREENSHOT:" in blk[0]:
                fr = self._load_frame_from_line(dt, blk[0], owner_dir=owner_dir)
                if fr is not None:
                    all_frames.append(fr)

        sampled_frames = _sample_evenly(all_frames, max_images)
        kept_lines = all_lines[-max_lines:] if len(all_lines) > max_lines else all_lines
        assert start_dt is not None and end_dt is not None
        return HistoryRecallResult(
            start_ts_str=start_dt.strftime("%Y-%m-%d %H:%M:%S"),
            end_ts_str=end_dt.strftime("%Y-%m-%d %H:%M:%S"),
            keyword=keyword.strip(),
            lines=kept_lines,
            frames=sampled_frames,
            total_matched_lines=len(all_lines),
            total_matched_frames=len(all_frames),
            range_desc=range_desc,
        )

    def stats(self) -> Dict[str, Any]:
        entries = self._all_entries()
        return {
            "session_id": self.session_id,
            "session_dir": str(self.session_dir),
            "history_file": str(self.history_path),
            "entries": len(entries),
            "last_frame_seq": self.last_frame_seq,
            "session_index": self.session_index(),
        }
