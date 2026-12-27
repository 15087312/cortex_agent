#!/usr/bin/env python3
"""存储保留与孤儿记录维护脚本（默认 --dry-run，--apply 才执行写入；清理 memory.db 前自动备份）。

覆盖三项：
1. data/memory.db：清理 chat_sessions 已删除但子表残留的孤儿记录，并 VACUUM。
2. data/api_log.db：清理高频 200 轮询噪声 + 超出保留天数/上限记录，并 VACUUM。
3. data/logs/：按年龄（默认 14 天）与总大小上限（默认 200 MB）清理轮转日志。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DERIVED_TABLES = (
    "chat_messages",
    "blackboard_observations",
    "blackboard_snapshots",
    "session_events",
    "session_projections",
    "context_snapshots",
)

POLLING_GET_PATHS = (
    "/stream/pet/voice/status",
    "/management/modules",
    "/stream/pet/skydive/v2/session/status",
    "/management/todos",
    "/setup/sensitive/status",
    "/.well-known/agent.json",
    "/stream/pet/window",
    "/config/memory-libs",
    "/management/perception",
    "/management/api-requests",
    "/management/api-requests/stats",
    "/management/dashboard",
    "/stream/pet/history",
    "/stream/proactive-log",
    "/stream/pet/move",
    "/stream/pet/last-reply",
    "/stream/status",
    "/stream/sessions",
    "/config",
    "/health",
    "/metrics",
    "/",
)

POLLING_POST_PATHS = (
    "/stream/pet/move",
    "/stream/pet/skydive/v2/exclude-regions",
)


def _prune_memory_db(db_path: Path, *, apply: bool, backup: bool) -> None:
    if not db_path.exists():
        print(f"[memory.db] skip (missing): {db_path}")
        return
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "chat_sessions" not in tables:
            print("[memory.db] skip: chat_sessions table not found")
            return
        total_orphans = 0
        counts: list[tuple[str, int, int]] = []
        for tbl in DERIVED_TABLES:
            if tbl not in tables:
                continue
            total = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            orphans = conn.execute(
                f"SELECT COUNT(*) FROM {tbl} WHERE NOT EXISTS ("
                f"SELECT 1 FROM chat_sessions cs WHERE cs.session_id = {tbl}.session_id)"
            ).fetchone()[0]
            counts.append((tbl, orphans, total))
            total_orphans += orphans
        before_bytes = db_path.stat().st_size
        print(f"[memory.db] size={before_bytes / 1048576:.1f} MB, total_orphans={total_orphans}")
        for tbl, orphans, total in counts:
            print(f"  - {tbl}: {orphans} orphans / {total} total")
        if not apply or total_orphans == 0:
            return
        if backup:
            bdir = db_path.parent / "backups"
            bdir.mkdir(parents=True, exist_ok=True)
            bpath = bdir / f"memory.db.{time.strftime('%Y%m%d_%H%M%S')}.bak"
            shutil.copy2(db_path, bpath)
            print(f"[memory.db] backup created: {bpath}")
        for tbl, orphans, _ in counts:
            if orphans:
                conn.execute(
                    f"DELETE FROM {tbl} WHERE NOT EXISTS ("
                    f"SELECT 1 FROM chat_sessions cs WHERE cs.session_id = {tbl}.session_id)"
                )
        conn.commit()
        conn.execute("VACUUM")
        after_bytes = db_path.stat().st_size
        print(f"[memory.db] cleaned {total_orphans} orphan rows; size={after_bytes / 1048576:.1f} MB")
    finally:
        conn.close()


def _prune_api_log_db(db_path: Path, *, apply: bool, retention_days: int, max_rows: int) -> None:
    if not db_path.exists():
        print(f"[api_log.db] skip (missing): {db_path}")
        return
    conn = sqlite3.connect(str(db_path))
    try:
        total = conn.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0]
        cutoff = time.time() - retention_days * 86400.0
        q_get = ",".join("?" for _ in POLLING_GET_PATHS)
        q_post = ",".join("?" for _ in POLLING_POST_PATHS)
        noise = conn.execute(
            f"SELECT COUNT(*) FROM api_requests WHERE status < 400 AND ("
            f"(method='GET' AND path IN ({q_get})) OR (method='POST' AND path IN ({q_post})))",
            (*POLLING_GET_PATHS, *POLLING_POST_PATHS),
        ).fetchone()[0]
        old_rows = conn.execute("SELECT COUNT(*) FROM api_requests WHERE ts < ?", (cutoff,)).fetchone()[0]
        before_bytes = db_path.stat().st_size
        print(
            f"[api_log.db] size={before_bytes / 1048576:.1f} MB, total={total}, "
            f"polling_noise_2xx={noise}, older_than_{retention_days}d={old_rows}, max_rows={max_rows}"
        )
        if not apply:
            return
        conn.execute(
            f"DELETE FROM api_requests WHERE status < 400 AND ("
            f"(method='GET' AND path IN ({q_get})) OR (method='POST' AND path IN ({q_post})))",
            (*POLLING_GET_PATHS, *POLLING_POST_PATHS),
        )
        conn.execute("DELETE FROM api_requests WHERE ts < ?", (cutoff,))
        remaining = conn.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0]
        if remaining > max_rows:
            conn.execute(
                "DELETE FROM api_requests WHERE id IN ("
                "SELECT id FROM api_requests ORDER BY ts ASC, id ASC LIMIT ?)",
                (remaining - max_rows,),
            )
        conn.commit()
        conn.execute("VACUUM")
        after_bytes = db_path.stat().st_size
        after_rows = conn.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0]
        print(f"[api_log.db] remaining={after_rows} rows; size={after_bytes / 1048576:.1f} MB")
    finally:
        conn.close()


def _prune_logs(log_dir: Path, *, apply: bool, max_age_days: int, max_total_mb: int) -> None:
    if not log_dir.exists():
        print(f"[logs] skip (missing): {log_dir}")
        return
    now = time.time()
    max_age_s = max_age_days * 86400.0
    max_bytes = max_total_mb * 1024 * 1024
    files = []
    total_bytes = 0
    for root, _dirs, names in os.walk(log_dir):
        for name in names:
            fp = Path(root) / name
            try:
                st = fp.stat()
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, fp))
            total_bytes += st.st_size
    files.sort(key=lambda item: item[0])
    to_delete: list[Path] = []
    rem_bytes = total_bytes
    for mtime, size, fp in files:
        # 保留 1 小时内活跃写入的非轮转文件
        is_recent_active = fp.suffix == ".log" and (now - mtime) < 3600 and fp.name.count(".") == 1
        if is_recent_active:
            continue
        if (now - mtime) > max_age_s or rem_bytes > max_bytes:
            to_delete.append(fp)
            rem_bytes -= size
    print(
        f"[logs] files={len(files)}, size={total_bytes / 1048576:.1f} MB, "
        f"delete_candidates={len(to_delete)}, projected={rem_bytes / 1048576:.1f} MB"
    )
    if not apply:
        return
    deleted = 0
    for fp in to_delete:
        try:
            fp.unlink()
            deleted += 1
        except OSError:
            pass
    print(f"[logs] deleted={deleted} files")


def main() -> int:
    parser = argparse.ArgumentParser(description="Prune Cortex SQLite logs, orphan memory rows, and rotated log files.")
    parser.add_argument("--apply", action="store_true", help="Actually apply deletions (default is dry-run).")
    parser.add_argument("--no-backup", action="store_true", help="Skip memory.db backup before cleanup.")
    parser.add_argument("--api-retention-days", type=int, default=7)
    parser.add_argument("--api-max-rows", type=int, default=50000)
    parser.add_argument("--log-max-age-days", type=int, default=14)
    parser.add_argument("--log-max-mb", type=int, default=200)
    args = parser.parse_args()

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== Cortex Storage Prune ({mode}) ===")
    data_dir = ROOT / "data"
    _prune_memory_db(data_dir / "memory.db", apply=args.apply, backup=not args.no_backup)
    _prune_api_log_db(
        data_dir / "api_log.db",
        apply=args.apply,
        retention_days=args.api_retention_days,
        max_rows=args.api_max_rows,
    )
    _prune_logs(
        data_dir / "logs",
        apply=args.apply,
        max_age_days=args.log_max_age_days,
        max_total_mb=args.log_max_mb,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
