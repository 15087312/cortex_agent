"""API 请求日志持久化存储（SQLite + 内存积累定时批量写）

- 持续记录、持久化到 data/api_log.db，可追溯历史
- 内存积累 + 每 1s 定时批量 flush（不阻塞事件循环，性能开销极小）
- 支持按 method/path/status/时间筛选、分页、统计
- 记录请求/响应体（截断存储），供排查详细参数与返回值
"""
import os
import sqlite3
import threading
import time

from typing import Optional

from utils.logger import setup_logger

logger = setup_logger("api_log_store")

_FLUSH_INTERVAL = 1.0
_BATCH_SIZE = 200
_PRUNE_INTERVAL_S = 3600.0
_PRUNE_EVERY_ROWS = 5000
_DEFAULT_RETENTION_DAYS = 7
_DEFAULT_MAX_ROWS = 50_000

# 存储上限：请求体 / 响应体截断长度（避免撑爆数据库）
_MAX_REQ_BODY = 4000
_MAX_RESP_BODY = 8000


# @link:block FnModulesManagementApiLogStoreDbPath_ea4237 = Structure
def _db_path() -> str:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(root, "data", "api_log.db")


class ApiLogStore:
    _instance: Optional["ApiLogStore"] = None
    _lock = threading.Lock()

# @link:block FnModulesManagementApiLogStoreInit_89fd75 = Structure
    def __init__(
        self,
        path: str = "",
        *,
        retention_days: int = _DEFAULT_RETENTION_DAYS,
        max_rows: int = _DEFAULT_MAX_ROWS,
    ):
        self._path = path or _db_path()
        self._retention_days = max(1, int(retention_days or _DEFAULT_RETENTION_DAYS))
        self._max_rows = max(100, int(max_rows or _DEFAULT_MAX_ROWS))
        self._last_prune_ts = 0.0
        self._rows_since_prune = 0
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        self._queue: list = []
        self._qlock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False, timeout=3)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        except sqlite3.Error:
            pass
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS api_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                time TEXT NOT NULL,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                status INTEGER NOT NULL,
                ms REAL NOT NULL DEFAULT 0,
                request_body TEXT NOT NULL DEFAULT '',
                response_body TEXT NOT NULL DEFAULT ''
            )"""
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_api_requests_ts ON api_requests(ts)")
        # 兼容旧库：缺列则 ALTER 补齐
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(api_requests)")}
        if "request_body" not in cols:
            self._conn.execute("ALTER TABLE api_requests ADD COLUMN request_body TEXT NOT NULL DEFAULT ''")
        if "response_body" not in cols:
            self._conn.execute("ALTER TABLE api_requests ADD COLUMN response_body TEXT NOT NULL DEFAULT ''")
        self._conn.commit()
        self._stop = threading.Event()
        t = threading.Thread(target=self._flush_loop, daemon=True, name="api-log-flush")
        self._thread = t
        t.start()

# @link:block FnModulesManagementApiLogStoreStop_72271b = Structure
    def stop(self) -> None:
        """停止后台 flush 线程并关闭连接（测试 teardown / 关闭时清理资源，防线程泄漏）"""
        self._stop.set()
        t = getattr(self, "_thread", None)
        if t and t.is_alive():
            t.join(timeout=2)
        try:
            if self._conn:
                try:
                    self.flush()
                except (OSError, RuntimeError, AttributeError, ValueError) as e:
                    logger.warning(f"[ApiLog] 停止时最终 flush 失败，日志可能丢失: {e}")
                self._conn.close()
        except (sqlite3.Error, OSError, RuntimeError) as e:
            logger.warning(f"[ApiLog] 关闭连接失败: {e}")
        self._conn = None  # type: ignore[assignment]

# @link:block FnModulesManagementApiLogStoreGetInstance_c19da0 = Structure
    @classmethod
    def get_instance(cls) -> "ApiLogStore":
        """端口优先取API 调用日志存储：接管 ``api_log_store`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("api_log_store")
        if factory is not None:
            return factory()
        return cls._builtin_instance()

# @link:block FnModulesManagementApiLogStoreBuiltinInstance_78a81e = Structure
    @classmethod
    def _builtin_instance(cls) -> "ApiLogStore":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ── 写入（内存积累）──

    # @link:block ApiLogAdd
    def add(self, method: str, path: str, status: int, duration_ms: float = 0.0,
            request_body: str = "", response_body: str = "") -> None:
        with self._qlock:
            self._queue.append((
                time.time(), time.strftime("%H:%M:%S"), method, path, status, duration_ms,
                (request_body or "")[:_MAX_REQ_BODY],
                (response_body or "")[:_MAX_RESP_BODY],
            ))
            if len(self._queue) >= _BATCH_SIZE:
                self._flush_locked()

# @link:block FnModulesManagementApiLogStoreFlushLoop_deb7e2 = Structure
    def _flush_loop(self):
        while not self._stop.is_set():
            time.sleep(_FLUSH_INTERVAL)
            try:
                self.flush()
            except (OSError, RuntimeError, AttributeError, ValueError) as e:
                # flush 循环死了之后不再有日志入库，但 store 仍报可用
                logger.warning(f"[ApiLog] flush 循环异常，日志可能中断: {e}", exc_info=True)

# @link:block FnModulesManagementApiLogStoreFlush_522a43 = Structure
    def flush(self) -> None:
        with self._qlock:
            if not self._queue:
                return
            self._flush_locked()

# @link:block FnModulesManagementApiLogStoreFlushLocked_4b36c4 = Structure
    def _flush_locked(self) -> None:
        if not self._queue or self._conn is None:
            return
        batch = self._queue
        self._queue = []
        try:
            self._conn.executemany(
                "INSERT INTO api_requests(ts, time, method, path, status, ms, request_body, response_body) VALUES (?,?,?,?,?,?,?,?)",
                batch,
            )
            self._conn.commit()
            self._rows_since_prune += len(batch)
            now = time.time()
            if (
                self._rows_since_prune >= _PRUNE_EVERY_ROWS
                or (now - self._last_prune_ts) >= _PRUNE_INTERVAL_S
            ):
                self._prune_locked(now=now)
        except (sqlite3.Error, OSError, RuntimeError) as e:
            logger.warning(f"[ApiLog] 写入失败: {e}")
            # 失败回填但限制上限，防止持久化故障时内存无限增长
            merged = batch + self._queue
            self._queue = merged[-5000:]

    def prune(self, *, retention_days: Optional[int] = None, max_rows: Optional[int] = None) -> int:
        """按 TTL 保留天数与最大行数上限清理过期记录，并执行增量回收与 WAL checkpoint。"""
        with self._qlock:
            return self._prune_locked(retention_days=retention_days, max_rows=max_rows)

    def _prune_locked(
        self,
        *,
        now: Optional[float] = None,
        retention_days: Optional[int] = None,
        max_rows: Optional[int] = None,
    ) -> int:
        if self._conn is None:
            return 0
        now_ts = time.time() if now is None else now
        keep_days = max(1, int(retention_days if retention_days is not None else self._retention_days))
        cap = max(100, int(max_rows if max_rows is not None else self._max_rows))
        deleted = 0
        try:
            cutoff = now_ts - keep_days * 86400.0
            cur = self._conn.execute("DELETE FROM api_requests WHERE ts < ?", (cutoff,))
            deleted += max(0, int(cur.rowcount or 0))
            total = int(self._conn.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0])
            if total > cap:
                overflow = total - cap
                cur2 = self._conn.execute(
                    "DELETE FROM api_requests WHERE id IN ("
                    "SELECT id FROM api_requests ORDER BY ts ASC, id ASC LIMIT ?"
                    ")",
                    (overflow,),
                )
                deleted += max(0, int(cur2.rowcount or 0))
            self._conn.commit()
            if deleted > 0:
                try:
                    self._conn.execute("PRAGMA incremental_vacuum(200)")
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.Error:
                    pass
            self._last_prune_ts = now_ts
            self._rows_since_prune = 0
        except (sqlite3.Error, OSError, RuntimeError) as e:
            logger.warning(f"[ApiLog] 保留清理失败: {e}")
        return deleted

    # ── 查询 ──

    # @link:block ApiLogQuery
    def query(self, method: str = "", path: str = "", status: int = 0,
              limit: int = 50, offset: int = 0, since_hours: float = 0.0,
              include_body: bool = True) -> list:
        where = []
        params: list = []
        if method:
            where.append("method=?"); params.append(method)
        if path:
            where.append("path LIKE ?"); params.append(f"%{path}%")
        if status:
            where.append("CAST(status AS TEXT) LIKE ?"); params.append(f"{int(status)}%")
        if since_hours > 0:
            where.append("ts>=?"); params.append(time.time() - since_hours * 3600)
        cols = "ts, time, method, path, status, ms" + (", request_body, response_body" if include_body else "")
        sql = f"SELECT {cols} FROM api_requests"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts DESC LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
        conn = sqlite3.connect(self._path, timeout=3)
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            item = {"time": r[1], "method": r[2], "path": r[3], "status": r[4], "ms": r[5]}
            if include_body:
                item["request_body"] = r[6]
                item["response_body"] = r[7]
            out.append(item)
        return out

# @link:block FnModulesManagementApiLogStoreCount_ad2400 = Structure
    def count(self, method: str = "", path: str = "", status: int = 0, since_hours: float = 0.0) -> int:
        where = []
        params: list = []
        if method:
            where.append("method=?"); params.append(method)
        if path:
            where.append("path LIKE ?"); params.append(f"%{path}%")
        if status:
            where.append("CAST(status AS TEXT) LIKE ?"); params.append(f"{int(status)}%")
        if since_hours > 0:
            where.append("ts>=?"); params.append(time.time() - since_hours * 3600)
        sql = "SELECT COUNT(*) FROM api_requests"
        if where:
            sql += " WHERE " + " AND ".join(where)
        conn = sqlite3.connect(self._path, timeout=3)
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()

# @link:block FnModulesManagementApiLogStoreStats_00e127 = Structure
    def stats(self, since_hours: float = 0.0) -> dict:
        conn = sqlite3.connect(self._path, timeout=3)
        try:
            since = time.time() - since_hours * 3600 if since_hours > 0 else 0
            base = "FROM api_requests"
            params: list = []
            if since > 0:
                base = "FROM api_requests WHERE ts>=?"
                params.append(since)
            by_method = dict(conn.execute(
                f"SELECT method, COUNT(*) {base} GROUP BY method", params
            ).fetchall())
            by_status = dict(conn.execute(
                f"SELECT status, COUNT(*) {base} GROUP BY status", params
            ).fetchall())
            total, avg_ms = conn.execute(
                f"SELECT COUNT(*), COALESCE(AVG(ms),0) {base}", params
            ).fetchone()
            return {
                "total": total,
                "avg_ms": round(avg_ms, 1),
                "by_method": {k: v for k, v in sorted(by_method.items(), key=lambda x: -x[1])},
                "by_status": {str(k): v for k, v in sorted(by_status.items(), key=lambda x: -x[1])},
            }
        finally:
            conn.close()
