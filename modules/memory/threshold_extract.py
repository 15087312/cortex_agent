"""按 owner_id 消息数阈值触发记忆总结（取代旧的"每轮两条链"）。

设计：
- 消息归属从 DB chat_messages.metadata.identity_name 读（落库时已写入）。
- 每个 owner 独立计数（memory_extract_state 表，全局累计、重启不丢）。
- 每条带身份的消息落库后调用 record_message() 累加；某 owner 达到阈值
  （MEMORY_EXTRACT_THRESHOLD，前端可配）时由调用方安排异步 check_and_extract()。
- check_and_extract() 只取该 owner 水位线之后的新增消息做一次总结，owner_id 固定为它，
  总结成功后仅扣除此页的计数，以原水位线为条件提交新水位线。
"""
import asyncio
import logging
import os
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, ContextManager, Literal

from infra.runtime_sqlite import RuntimeStore, owner_alive, runtime_path

logger = logging.getLogger(__name__)

# 按 owner 维度防并发重入（同一 owner 正在总结时写入持久化待处理队列，避免丢回合与双倍账单）
_in_flight_owners: set = set()
_pending_turn_queues: dict[str, list[dict[str, str]]] = {}  # 兼容旧测试清理；权威队列为 SQLite 表
_extracted_turn_ids: set[tuple[str, str]] = set()  # 仅在持久队列标记 completed 后写入的内存缓存
_background_extract_tasks: set[asyncio.Task] = set()
_MAX_EXTRACTED_TURN_IDS = 2048
# 默认不设硬上限（0=持久化队列全量排队，不静默丢弃）；若显式设正数，溢出时拒绝并保持可重试
_MAX_PENDING_TURNS_PER_OWNER = 0

_TURN_EXTRACT_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_turn_extract_queue (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    turn_key TEXT NOT NULL,
    session_id TEXT NOT NULL,
    user_text TEXT NOT NULL,
    assistant_text TEXT NOT NULL,
    user_msg_id TEXT NOT NULL DEFAULT '',
    assistant_msg_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','inflight','completed','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    owner_pid INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL,
    UNIQUE(owner_id, turn_key)
);
CREATE TABLE IF NOT EXISTS memory_turn_extract_leases (
    owner_id TEXT PRIMARY KEY,
    fence INTEGER NOT NULL,
    turn_seq INTEGER NOT NULL,
    owner_pid INTEGER NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turn_extract_owner_status
    ON memory_turn_extract_queue(owner_id, status, seq);
"""

EnqueueStatus = Literal["enqueued", "duplicate_completed", "duplicate_pending", "overflow"]


class TurnLeaseLost(RuntimeError):
    """提取结果的租约已被回收。"""


_turn_write_guard: ContextVar[Callable[[], ContextManager] | None] = ContextVar(
    "turn_extract_write_guard", default=None
)


def turn_write_guard():
    guard = _turn_write_guard.get()
    return guard() if guard else nullcontext()


class TurnExtractQueue(RuntimeStore):
    """回合结束记忆抽取的持久化待处理队列（成功入库后才标记 completed，失败与溢出均可重试）。"""

    def __init__(self, path: str | None = None, *, lease_seconds: float = 90, clock=time.time):
        if not 0 < lease_seconds < float("inf"):
            raise ValueError("租约时长必须为正且有限")
        super().__init__(path, _TURN_EXTRACT_SCHEMA)
        self.lease_seconds = lease_seconds
        self.clock = clock

    def enqueue(
        self,
        owner_id: str,
        turn_key: str,
        item: dict[str, str],
        *,
        max_pending: int = 0,
    ) -> EnqueueStatus:
        now = time.time()
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT status, owner_pid FROM memory_turn_extract_queue WHERE owner_id=? AND turn_key=?",
                (owner_id, turn_key),
            ).fetchone()
            if row is not None:
                st = str(row["status"])
                if st == "completed":
                    return "duplicate_completed"
                if st in ("pending", "inflight"):
                    return "duplicate_pending"
                # inflight 只能由 claim_next 回收，不能在入队时改写原消息。
                conn.execute(
                    """UPDATE memory_turn_extract_queue
                       SET session_id=?, user_text=?, assistant_text=?, user_msg_id=?, assistant_msg_id=?,
                           status='pending', owner_pid=0, last_error='', updated_at=?
                       WHERE owner_id=? AND turn_key=?""",
                    (
                        item["session_id"], item["user_text"], item["assistant_text"],
                        item["user_msg_id"], item["assistant_msg_id"], now,
                        owner_id, turn_key,
                    ),
                )
                return "enqueued"
            if max_pending > 0:
                pending_count = int(conn.execute(
                    """SELECT COUNT(*) FROM memory_turn_extract_queue
                       WHERE owner_id=? AND status IN ('pending','inflight')""",
                    (owner_id,),
                ).fetchone()[0])
                if pending_count >= max_pending:
                    return "overflow"
            conn.execute(
                """INSERT INTO memory_turn_extract_queue(
                       owner_id, turn_key, session_id, user_text, assistant_text,
                       user_msg_id, assistant_msg_id, status, attempts, owner_pid,
                       last_error, created_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,'pending',0,0,'',?,?)""",
                (
                    owner_id, turn_key, item["session_id"], item["user_text"], item["assistant_text"],
                    item["user_msg_id"], item["assistant_msg_id"], now, now,
                ),
            )
            return "enqueued"

    def claim_next(self, owner_id: str) -> dict[str, Any] | None:
        with self.connect(write=True) as conn:
            now = self.clock()
            lease = conn.execute(
                "SELECT * FROM memory_turn_extract_leases WHERE owner_id=?", (owner_id,)
            ).fetchone()
            if lease and lease["expires_at"] > now and owner_alive(lease["owner_pid"]):
                return None
            if not lease:
                # 老版本运行中的消费者未持有租约。等其退出后才能接管。
                legacy = conn.execute(
                    "SELECT owner_pid FROM memory_turn_extract_queue WHERE owner_id=? AND status='inflight'",
                    (owner_id,),
                )
                if any(owner_alive(row["owner_pid"]) for row in legacy):
                    return None
            # 失败回合保持原顺序，重试前不得消费其后的回合。
            row = conn.execute(
                """SELECT * FROM memory_turn_extract_queue
                   WHERE owner_id=? AND status!='completed' ORDER BY seq LIMIT 1""",
                (owner_id,),
            ).fetchone()
            if not row or row["status"] == "failed":
                return None
            # 旧版可能留下多个 inflight。接管时恢复其余回合的原始排队位置。
            conn.execute(
                """UPDATE memory_turn_extract_queue SET status='pending', owner_pid=0, updated_at=?
                   WHERE owner_id=? AND status='inflight' AND seq!=?""",
                (now, owner_id, row["seq"]),
            )
            fence = (lease["fence"] if lease else 0) + 1
            conn.execute(
                """INSERT INTO memory_turn_extract_leases VALUES (?,?,?,?,?)
                   ON CONFLICT(owner_id) DO UPDATE SET
                       fence=excluded.fence, turn_seq=excluded.turn_seq,
                       owner_pid=excluded.owner_pid, expires_at=excluded.expires_at""",
                (owner_id, fence, row["seq"], os.getpid(), now + self.lease_seconds),
            )
            conn.execute(
                """UPDATE memory_turn_extract_queue
                   SET status='inflight', attempts=attempts+1, owner_pid=?, updated_at=?
                   WHERE seq=?""", (os.getpid(), now, row["seq"]),
            )
            return dict(row, fence=fence, status="inflight", attempts=row["attempts"] + 1,
                        owner_pid=os.getpid())

    def _renew(self, conn, owner_id: str, fence: int) -> bool:
        now = self.clock()
        result = conn.execute(
            """UPDATE memory_turn_extract_leases SET expires_at=?
               WHERE owner_id=? AND fence=? AND owner_pid=? AND expires_at>?""",
            (now + self.lease_seconds, owner_id, fence, os.getpid(), now),
        )
        return result.rowcount == 1

    def renew(self, owner_id: str, fence: int) -> bool:
        with self.connect(write=True) as conn:
            return self._renew(conn, owner_id, fence)

    @contextmanager
    def guard_writes(self, owner_id: str, fence: int):
        # 模型调用在事务外执行。打开写事务后验证租约，并阻止接管者
        # 在 EventReducer 同步写入事件和因果图期间获得新版本。
        with self.connect(write=True) as conn:
            if not self._renew(conn, owner_id, fence):
                raise TurnLeaseLost("提取结果已过期")
            yield
            conn.execute(
                "UPDATE memory_turn_extract_leases SET expires_at=? WHERE owner_id=? AND fence=?",
                (self.clock() + self.lease_seconds, owner_id, fence),
            )

    def _finish(self, owner_id: str, turn_key: str, fence: int, *, error: str | None) -> bool:
        with self.connect(write=True) as conn:
            now = self.clock()
            lease = conn.execute(
                """SELECT turn_seq FROM memory_turn_extract_leases
                   WHERE owner_id=? AND fence=? AND owner_pid=? AND expires_at>?""",
                (owner_id, fence, os.getpid(), now),
            ).fetchone()
            if not lease:
                return False
            changed = conn.execute(
                """UPDATE memory_turn_extract_queue
                   SET status=?, owner_pid=0, last_error=?, updated_at=?, completed_at=?,
                       user_text=CASE WHEN ? THEN '' ELSE user_text END,
                       assistant_text=CASE WHEN ? THEN '' ELSE assistant_text END
                   WHERE seq=? AND turn_key=? AND status='inflight'""",
                ("failed" if error is not None else "completed", (error or "")[:500], now,
                 now if error is None else None, error is None, error is None, lease["turn_seq"], turn_key),
            )
            if changed.rowcount != 1:
                return False
            # 保留单调递增的版本，即使 owner 的待处理队列已清空。
            conn.execute(
                "UPDATE memory_turn_extract_leases SET owner_pid=0, expires_at=0 WHERE owner_id=?",
                (owner_id,),
            )
            return True

    def mark_completed(self, owner_id: str, turn_key: str, *, fence: int) -> bool:
        return self._finish(owner_id, turn_key, fence, error=None)

    def mark_failed(self, owner_id: str, turn_key: str, error: str = "", *, fence: int) -> bool:
        return self._finish(owner_id, turn_key, fence, error=error)

    def requeue_failed(self, owner_id: str | None = None) -> int:
        now = self.clock()
        with self.connect(write=True) as conn:
            if owner_id:
                cur = conn.execute(
                    "UPDATE memory_turn_extract_queue SET status='pending', owner_pid=0, updated_at=? WHERE owner_id=? AND status='failed'",
                    (now, owner_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE memory_turn_extract_queue SET status='pending', owner_pid=0, updated_at=? WHERE status='failed'",
                    (now,),
                )
            return int(cur.rowcount)

    def requeue_transient_failures(self) -> int:
        """恢复短暂失败。有限重试后保留队首和原文供显式重试。"""
        with self.connect(write=True) as conn:
            now = self.clock()
            return conn.execute(
                """UPDATE memory_turn_extract_queue SET status='pending', updated_at=?
                   WHERE status='failed' AND attempts<3 AND updated_at+30*attempts<=?""",
                (now, now),
            ).rowcount

    def pending_owners(self, *, include_failed: bool = False) -> list[str]:
        statuses = "('pending','inflight','failed')" if include_failed else "('pending','inflight')"
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT owner_id FROM memory_turn_extract_queue WHERE status IN {statuses} ORDER BY owner_id"
            ).fetchall()
            return [str(r["owner_id"]) for r in rows]

    def get_turn(self, owner_id: str, turn_key: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_turn_extract_queue WHERE owner_id=? AND turn_key=?",
                (owner_id, turn_key),
            ).fetchone()
            return dict(row) if row else None


_turn_extract_queue: TurnExtractQueue | None = None


def get_turn_extract_queue() -> TurnExtractQueue:
    global _turn_extract_queue
    target_path = runtime_path()
    if _turn_extract_queue is None or _turn_extract_queue.path != target_path:
        _turn_extract_queue = TurnExtractQueue(str(target_path))
    return _turn_extract_queue


async def _renew_turn_lease(queue: TurnExtractQueue, owner_id: str, fence: int) -> None:
    while True:
        await asyncio.sleep(queue.lease_seconds / 3)
        if not queue.renew(owner_id, fence):
            return


async def _drain_owner_queue(canonical_owner: str, queue: TurnExtractQueue) -> tuple[int, bool]:
    """串行消费指定 owner 的持久化待处理队列；成功入库后才标记 completed。"""
    _in_flight_owners.add(canonical_owner)
    completed_count = 0
    any_ok = False
    try:
        while True:
            current = queue.claim_next(canonical_owner)
            if current is None:
                break
            turn_key = str(current["turn_key"])
            parts: list[str] = []
            refs: list[dict[str, str]] = []
            if current["user_text"]:
                refs.append({"message_id": current["user_msg_id"], "session_id": current["session_id"], "time": ""})
                parts.append(f"[消息 {len(refs)}] user: {current['user_text']}")
            refs.append({"message_id": current["assistant_msg_id"], "session_id": current["session_id"], "time": ""})
            parts.append(f"[消息 {len(refs)}] assistant: {current['assistant_text']}")
            text = "\n".join(parts)
            fence = current["fence"]
            guard_token = _turn_write_guard.set(lambda: queue.guard_writes(canonical_owner, fence))
            renewal = asyncio.create_task(_renew_turn_lease(queue, canonical_owner, fence))
            try:
                ok = await _summarize(current["session_id"], text, canonical_owner, source_refs=refs)
            except asyncio.CancelledError:
                queue.mark_failed(canonical_owner, turn_key, "cancelled", fence=fence)
                raise
            except Exception as exc:
                logger.warning(
                    "[事件记忆] 回合提取失败 (owner=%s, turn=%s, err=%s)",
                    canonical_owner, turn_key, type(exc).__name__,
                )
                ok = False
            finally:
                _turn_write_guard.reset(guard_token)
                renewal.cancel()
                renewed = await asyncio.gather(renewal, return_exceptions=True)
                if isinstance(renewed[0], Exception):
                    logger.warning("[事件记忆] 续约失败 (%s)", type(renewed[0]).__name__)
            if not ok:
                queue.mark_failed(canonical_owner, turn_key, "extraction_failed", fence=fence)
                break
            if not queue.mark_completed(canonical_owner, turn_key, fence=fence):
                break
            if current["assistant_msg_id"]:
                if len(_extracted_turn_ids) >= _MAX_EXTRACTED_TURN_IDS:
                    _extracted_turn_ids.clear()
                _extracted_turn_ids.add((canonical_owner, str(current["assistant_msg_id"])))
            completed_count += 1
            any_ok = True
    finally:
        _in_flight_owners.discard(canonical_owner)
    return completed_count, any_ok


async def drain_pending_turn_extractions(
    owner_id: str | None = None,
    *,
    include_failed: bool = False,
) -> int:
    """补偿消费持久化队列中滞留的 pending / 崩溃遗留 inflight（可选含 failed）回合。"""
    try:
        from config.settings import settings as cfg
        if not getattr(cfg, "MEMORY_SUMMARY_ENABLED", True):
            return 0
    except ImportError:
        pass
    queue = get_turn_extract_queue()
    if owner_id:
        canon = _normalize_extracted_owner(owner_id) or owner_id
        if include_failed:
            queue.requeue_failed(canon)
        owners = [canon]
    else:
        if include_failed:
            queue.requeue_failed()
        owners = queue.pending_owners(include_failed=False)
    total = 0
    for owner in owners:
        if owner in _in_flight_owners:
            continue
        done_n, _ = await _drain_owner_queue(owner, queue)
        total += done_n
    return total


async def maintain_turn_extract_queue() -> None:
    """启动时接手崩溃残留，定期回收租约并恢复可重试的队首。"""
    from config.settings import settings

    while True:
        if settings.MEMORY_SUMMARY_ENABLED:
            try:
                get_turn_extract_queue().requeue_transient_failures()
                await drain_pending_turn_extractions()
            except (sqlite3.Error, OSError) as exc:
                logger.warning("[事件记忆] 回合队列补偿失败 (%s)", type(exc).__name__)
        await asyncio.sleep(15)


async def extract_turn_memory(
    session_id: str,
    owner_id: str,
    *,
    user_text: str = "",
    assistant_text: str = "",
    user_msg_id: str = "",
    assistant_msg_id: str = "",
) -> bool:
    """在一轮对话完全结束（全部模型停止活动且总指挥给出最终答案）后提取该轮记忆。

    - 尊重 settings.MEMORY_SUMMARY_ENABLED 开关。
    - 先写入 SQLite 持久化待处理队列；只有成功入库后才标记 completed。
    - 失败、进程退出或显式队列上限溢出时绝不静默丢弃或提前去重，均返回可重试语义。
    - 同 owner 并发到达时串行排队消费，避免重复 LLM 调用与丢回合。
    """
    try:
        from config.settings import settings as cfg
        if not getattr(cfg, "MEMORY_SUMMARY_ENABLED", True):
            return False
    except ImportError as _exc:
        logger.debug("[extract_turn_memory] 导入 settings 失败，按默认开启: %s", _exc)

    clean_assistant = str(assistant_text or "").strip()
    clean_user = str(user_text or "").strip()
    if not clean_assistant:
        return False

    canonical_owner = _normalize_extracted_owner(owner_id or "large::large_primary") or "large::large_primary"
    clean_assistant_id = str(assistant_msg_id or "")
    turn_key = clean_assistant_id if clean_assistant_id else f"anon_{uuid.uuid4().hex}"
    item = {
        "session_id": str(session_id or ""),
        "user_text": clean_user,
        "assistant_text": clean_assistant,
        "user_msg_id": str(user_msg_id or ""),
        "assistant_msg_id": clean_assistant_id,
    }
    try:
        queue = get_turn_extract_queue()
        status = queue.enqueue(
            canonical_owner,
            turn_key,
            item,
            max_pending=max(0, int(_MAX_PENDING_TURNS_PER_OWNER or 0)),
        )
    except (sqlite3.Error, OSError) as exc:
        logger.warning(
            "[事件记忆] 持久化待处理队列写入失败，允许后续重试 (owner=%s, turn=%s, err=%s)",
            canonical_owner, turn_key, type(exc).__name__,
        )
        return False

    if status == "overflow":
        logger.warning(
            "[事件记忆] 回合记忆待处理队列已满，拒绝接收但未标记完成，允许后续重试 (owner=%s, turn=%s, limit=%s)",
            canonical_owner, turn_key, _MAX_PENDING_TURNS_PER_OWNER,
        )
        return False
    if status in ("duplicate_completed", "duplicate_pending"):
        return False

    if canonical_owner in _in_flight_owners:
        return True

    _done, any_ok = await _drain_owner_queue(canonical_owner, queue)
    return any_ok


def schedule_turn_end_extraction(
    session_id: str,
    owner_id: str,
    *,
    user_text: str = "",
    assistant_text: str = "",
    user_msg_id: str = "",
    assistant_msg_id: str = "",
) -> None:
    """非阻塞调度回合结束记忆抽取，并保留强引用防止任务被 GC 回收。"""
    try:
        from config.settings import settings as cfg
        if not getattr(cfg, "MEMORY_SUMMARY_ENABLED", True):
            return
    except ImportError:
        pass
    if not str(assistant_text or "").strip():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(
        extract_turn_memory(
            session_id,
            owner_id,
            user_text=user_text,
            assistant_text=assistant_text,
            user_msg_id=user_msg_id,
            assistant_msg_id=assistant_msg_id,
        )
    )
    _background_extract_tasks.add(task)
    task.add_done_callback(_background_extract_tasks.discard)


# @link:block FnModulesMemoryThresholdExtractGetThreshold_9e2bcd = Structure
def get_threshold() -> int:
    try:
        from config.settings import settings as cfg
        return max(5, int(getattr(cfg, "MEMORY_EXTRACT_THRESHOLD", 30) or 30))
    except (ImportError, TypeError, ValueError, KeyError, AttributeError):
        return 30


# @link:block FnModulesMemoryThresholdExtractRecordMessage_231076 = Structure
def record_message(repo: Any, identity_name: str, msg_id: str) -> bool:
    """一条带身份的消息落库后累加计数；返回是否达到阈值（达到则调用方应触发总结）。

    仅当 msg_id 比水位线更新才计数（防重复）。返回 True 表示本次累加后已达阈值。
    """
    if not repo or not identity_name or not msg_id:
        return False
    try:
        state = repo.get_memory_extract_state(identity_name)
        # 同一消息 id 重复触发不重复计数（去重在计数前拦截）
        if msg_id == (state.get("last_counted_id") or ""):
            return False
        # 累加计数，但不推进 last_message_id 水位线——水位线是"已总结到哪条"，
        # 只在总结完成后由 reset_memory_extract_count 推进。
        count = repo.bump_memory_extract_count(identity_name, 1, counted_message_id=msg_id)
        return count >= get_threshold()
    except Exception as e:
        logger.debug(f"[threshold_extract] 计数失败 (非致命): {e}")
        return False


# @link:block FnModulesMemoryThresholdExtractCheckAndExtract_d589c2 = Structure
async def check_and_extract(session_id: str) -> int:
    """检查所有达阈值的 owner 并逐个总结，返回本次总结的 owner 数量。

    由调用方在阈值达到后以 asyncio.create_task 方式安排（不在消息落库路径同步等待 LLM）。
    """
    try:
        from config.settings import settings as cfg
        if not getattr(cfg, "MEMORY_SUMMARY_ENABLED", True):
            return 0
    except ImportError as _exc:
        logger.debug("[check_and_extract] 导入 settings 失败，按默认开启: %s", _exc)

    from modules.database.session_repo import get_session_repo
    repo = get_session_repo()
    if not repo:
        return 0

    threshold = get_threshold()
    done = 0
    try:
        for owner_id in repo.pending_memory_owners(threshold):
            if owner_id in _in_flight_owners:
                continue
            state = repo.get_memory_extract_state(owner_id)
            if state.get("pending_count", 0) < threshold:
                continue
            msgs = repo.get_mem_messages_for_owner(
                owner_id, after_message_id=state.get("last_message_id", ""), limit=threshold * 2
            )
            if not msgs:
                repo.reset_memory_extract_count(
                    owner_id,
                    processed=int(state.get("pending_count", 0)),
                    expected_anchor=state.get("last_message_id", ""),
                )
                continue
            parts = []
            refs = []
            for m in msgs:
                role = m.get("role", "")
                content = str(m.get("content", "") or "")
                if content.strip():
                    refs.append({"message_id": str(m.get("id") or ""),
                                 "session_id": str(m.get("session_id") or session_id),
                                 "time": str(m.get("created_at") or "")})
                    parts.append(f"[消息 {len(refs)}] {role}: {content}")
            text = "\n".join(parts)
            _in_flight_owners.add(owner_id)
            try:
                ok = not text or await _summarize(session_id, text, owner_id, source_refs=refs)
            finally:
                _in_flight_owners.discard(owner_id)
            if ok and repo.reset_memory_extract_count(
                owner_id, last_message_id=msgs[-1]["id"], processed=len(msgs),
                expected_anchor=state.get("last_message_id", ""),
            ):
                done += 1
                logger.info(
                    f"[事件记忆] owner={owner_id} 达阈值({threshold})，总结 {len(msgs)} 条消息完成"
                )
    except Exception as e:
        # fire-and-forget 任务：失败后既无记忆摘要，水位也不推进，且成功路径会打 info
        logger.warning(f"[事件记忆] check_and_extract 失败: {e}", exc_info=True)
    return done


def _normalize_extracted_owner(raw_owner: str) -> str:
    """将消息 metadata.identity_name 规范化为 `{tier}::{model_id}`（未知或有歧义的自定义名保留原值）。"""
    cleaned = str(raw_owner or "").strip()
    if not cleaned or "::" in cleaned or cleaned.startswith("pet:"):
        return cleaned
    from infra import ports
    from infra.memory_scope import build_canonical_owner_id, normalize_caller_tier

    identities: dict = {}
    provider = ports.resolve("security.identities")
    if provider is not None and hasattr(provider, "get_identities"):
        try:
            identities = provider.get_identities() or {}
        except (AttributeError, TypeError, ValueError, RuntimeError):
            identities = {}
    else:
        try:
            from infra.security_gate import _identity_provider
            booted = _identity_provider()
            if booted is not None and hasattr(booted, "get_identities"):
                identities = booted.get_identities() or {}
        except (ImportError, AttributeError, TypeError, ValueError):
            identities = {}
        except RuntimeError:
            identities = {}

    for tpl_key, tpl in identities.items():
        if not isinstance(tpl, dict):
            continue
        tier = normalize_caller_tier(str(tpl.get("tier") or ""))
        mid = str(tpl.get("model_id") or "").strip()
        name = str(tpl.get("name") or "").strip()
        role = str(tpl.get("role") or tpl_key).strip()
        if tier and mid and cleaned in (name, mid, role, tpl_key):
            canon = build_canonical_owner_id(tier, mid)
            if canon:
                return canon

    # 回退查询持久化 AgentInstanceRecord（仅在 display_name 唯一对应单个 owner_id 时归一化，避免重名串台）
    try:
        from modules.database.chat_models import AgentInstanceRecord
        from modules.database.session_repo import get_session_repo

        repo = get_session_repo()
        if repo is not None and hasattr(repo, "_session"):
            with repo._session() as s:
                rows = (
                    s.query(AgentInstanceRecord.owner_id)
                    .filter(AgentInstanceRecord.display_name == cleaned)
                    .all()
                )
                distinct_owners = {str(r[0] or "").strip() for r in rows if str(r[0] or "").strip()}
                if len(distinct_owners) == 1:
                    return next(iter(distinct_owners))
    except (ImportError, AttributeError, TypeError, ValueError):
        pass
    except (OSError, RuntimeError):
        pass
    return cleaned


# @link:block FnModulesMemoryThresholdExtractSummarize_766ac2 = Structure
async def _summarize(session_id: str, conversation_text: str, owner_id: str, *,
                     source_refs: list[dict[str, str]] | None = None) -> bool:
    """调用 EventReducer 总结并落库（只总结传入文本，owner_id 统一规范化）。"""
    try:
        from config.settings import settings
        from modules.memory.embedding import get_embedding_engine
        from modules.memory.event_reducer import EventReducer, get_memory_model_client
        from modules.memory.event_store import EventStore

        canonical_owner = _normalize_extracted_owner(owner_id)
        model_client = get_memory_model_client()
        _owned_temp_client = None
        if model_client is None:
            try:
                from infra.model.small_model_client import SmallModelClient
                model_client = SmallModelClient(
                    api_key=settings.SMALL_MODEL_API_KEY or settings.LARGE_MODEL_API_KEY,
                    api_url=settings.SMALL_MODEL_API_URL or settings.LARGE_MODEL_API_URL,
                    enable_thinking=False,
                )
                _owned_temp_client = model_client  # 本函数独占：用完必须关闭，否则每次抽取泄漏一个 aiohttp 会话
            except Exception as e:
                logger.debug(f"[threshold_extract] 模型客户端创建失败: {e}")

        reducer = EventReducer(
            model_client=model_client,
            store=EventStore.get_instance(),
            embedder=get_embedding_engine(),
            max_tokens=settings.MEMORY_MODEL_MAX_TOKENS,
        )
        _prev_reducer_client = None
        _synced_reducer = False
        _reducer_obj = None
        if model_client:
            try:
                from modules.memory.event_reducer import get_reducer
                _reducer_obj = get_reducer()
                _prev_reducer_client = getattr(_reducer_obj, "_model_client", None)
                _reducer_obj._model_client = model_client
                _synced_reducer = True
            except (ImportError, AttributeError) as _exc:
                logger.debug("[_summarize] 同步 reducer model_client 跳过: %s", _exc)

        if model_client is None:
            return False
        try:
            await reducer.reduce(session_id, conversation_text, owner_id=canonical_owner, source_refs=source_refs)
        finally:
            if _owned_temp_client is not None:
                if _synced_reducer and _reducer_obj is not None and getattr(_reducer_obj, "_model_client", None) is _owned_temp_client:
                    _reducer_obj._model_client = _prev_reducer_client
                try:
                    await _owned_temp_client.close()
                except Exception as _close_err:
                    logger.debug(f"[threshold_extract] 关闭临时模型客户端失败: {_close_err}")
        if getattr(reducer, "last_llm_failed", False) or getattr(reducer, "last_write_failed", False):
            logger.warning(
                f"[threshold_extract] owner={owner_id} 提取或持久化未完成，保留 pending_count 与水位线等待重试"
            )
            return False
        # 仅当 reduce 真正完成 LLM 调用且无异常时（即使本批对话无值得记忆的新事件），才推进水位。
        return True
    except Exception as e:
        logger.warning(f"[threshold_extract] 总结失败: {e}", exc_info=True)
        return False
