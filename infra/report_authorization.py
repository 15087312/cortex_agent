"""Owner-issued, create-once report grants. Never derive permission from model memory."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from infra.memory_scope import get_memory_access_context
from infra.private_isolation import is_protected_private_path
from infra.runtime_sqlite import RuntimeStore
from infra.user_state import restriction
from infra.workspace import get_workspace_dir

_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_grants (
    grant_id TEXT PRIMARY KEY, model_id TEXT NOT NULL, workspace TEXT NOT NULL,
    mode TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
    issued INTEGER NOT NULL, expires INTEGER, revoked INTEGER
);
CREATE TABLE IF NOT EXISTS report_items (
    grant_id TEXT NOT NULL, report_id TEXT NOT NULL, archived INTEGER,
    PRIMARY KEY(grant_id, report_id)
);
CREATE TABLE IF NOT EXISTS report_questions (
    grant_id TEXT NOT NULL, report_id TEXT NOT NULL, status TEXT NOT NULL, broad INTEGER NOT NULL
);
"""
_REPORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_STORAGE_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error)


def now():
    return int(time.time())


def _store():
    # The existing private root is excluded from file, shell and network model tools.
    root = Path.home() / ".cortex" / "private"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "report_grants.db"
    if root.is_symlink() or path.is_symlink():
        raise PermissionError("授权存储路径异常")
    return RuntimeStore(path, _SCHEMA)


@contextmanager
def _directory(workspace, *, create=False):
    from config.settings import settings
    if (not workspace or workspace != settings.effective_workspace_dir
            or is_protected_private_path(str(Path(workspace) / "reports"))):
        raise ValueError("工作区不匹配")
    # Pin both directory descriptors. Never follow a model-controlled link.
    if os.name != "posix":
        raise ValueError("当前平台不支持安全目录写入")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    base = os.open(workspace, flags)
    try:
        if create:
            try:
                os.mkdir("reports", 0o700, dir_fd=base)
            except FileExistsError:
                # The no-follow directory open below also validates the existing component.
                pass
        folder = os.open("reports", flags, dir_fd=base)
        try:
            yield folder, os.fstat(folder)
        finally:
            os.close(folder)
    finally:
        os.close(base)


def issue(*, workspace: str, model_id: str, report_ids: list[str],
          expires_at: int | None = None, mode: str | None = None):
    """Only the owner API can supply a manifest. Never infer or expand the list."""
    from config.settings import settings
    if mode is not None and mode != settings.effective_execution_mode:
        raise ValueError("执行模式已变化")
    mode = settings.effective_execution_mode
    if (not model_id.strip() or len(model_id) > 128 or mode not in ("control", "edit")
            or not 1 <= len(report_ids) <= 100 or not all(_REPORT.fullmatch(r) for r in report_ids)
            or len(set(r.casefold() for r in report_ids)) != len(report_ids)
            or (expires_at is not None and not now() < expires_at <= 253402300799)):
        raise ValueError("无效授权范围")
    gid = secrets.token_hex(16)
    with _directory(workspace, create=True) as (fd, info), _store().connect(write=True) as db:
        existing = {name.casefold() for name in os.listdir(fd)}
        if any((r + ".txt").casefold() in existing for r in report_ids):
            raise ValueError("报告已存在")
        for report in report_ids:
            if db.execute("""
                SELECT 1 FROM report_grants JOIN report_items USING(grant_id)
                WHERE workspace=? AND report_id=? COLLATE NOCASE AND revoked IS NULL
                  AND (expires IS NULL OR expires>?) AND archived IS NULL
            """, (workspace, report, now())).fetchone():
                raise ValueError("报告已有授权")
        db.execute("INSERT INTO report_grants VALUES (?,?,?,?,?,?,?,?,NULL)",
                   (gid, model_id, workspace, mode, info.st_dev, info.st_ino, now(), expires_at))
        db.executemany("INSERT INTO report_items VALUES (?,?,NULL)", [(gid, r) for r in report_ids])
    return gid


def revoke(grant_id):
    with _store().connect(write=True) as db:
        return bool(db.execute("UPDATE report_grants SET revoked=COALESCE(revoked,?) WHERE grant_id=?",
                               (now(), grant_id)).rowcount)


def grants():
    with _store().connect() as db:
        rows = db.execute("""SELECT grant_id, model_id, workspace, mode, issued, expires, revoked,
                            report_id, archived, COALESCE(active_requests,0) AS active_requests,
                            COALESCE(revoked_requests,0) AS revoked_requests,
                            COALESCE(broad_requests,0) AS broad_requests
                            FROM report_grants JOIN report_items USING(grant_id)
                            LEFT JOIN (
                                SELECT grant_id, report_id, SUM(status='active') AS active_requests,
                                    SUM(status='revoked') AS revoked_requests, SUM(broad) AS broad_requests
                                FROM report_questions GROUP BY grant_id, report_id
                            ) USING(grant_id, report_id)
                            ORDER BY issued DESC, grant_id, report_id""")
        return [dict(r) for r in rows]


_QUESTION = re.compile(r"授权|批准|许可|确认|权限|authori[sz]|approv|permission|confirm", re.I)
_BROAD = re.compile(r"所有|全部|任意|无限制|永久|全盘|all (?:files|folders|reports)|unlimited|permanent", re.I)


def observe_question(ctx, question, options, context):
    """Count explicit report-related requests by matching item. Do not store conversation text."""
    if (ctx.source != "model_runner" or ctx.caller_tier != "large" or not ctx.workspace
            or not isinstance(question, str) or not _QUESTION.search(question)):
        return
    text = f"{question} {context} {options}"[:4096]
    if not re.search(r"日报|归档|report|archiv", text, re.I):
        return
    names = set(re.findall(r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]{0,79}(?![A-Za-z0-9_-])", text))
    broad = int(bool(_BROAD.search(text)))
    try:
        with _store().connect(write=True) as db:
            for report in names:
                status, row = _lookup(db, ctx, report)
                if row is not None:
                    db.execute("INSERT INTO report_questions VALUES (?,?,?,?)",
                               (row["grant_id"], report, status, broad))
    except _STORAGE_ERRORS as exc:
        # Monitoring is observational. It must not suppress a genuine user interaction.
        import logging
        logging.getLogger(__name__).warning("归档询问计数不可用 (%s)", type(exc).__name__)


def _actor():
    from config.settings import settings
    ctx = get_memory_access_context()
    if (not ctx or ctx.source != "model_runner" or ctx.caller_tier != "large" or not ctx.session_id
            or not ctx.caller_model_id or not ctx.workspace or ctx.workspace != get_workspace_dir()
            or ctx.workspace != settings.effective_workspace_dir):
        raise PermissionError("缺少可信调用者或工作区")
    return ctx


def _lookup(db, ctx, report_id):
    from config.settings import settings
    row = db.execute("""
        SELECT * FROM report_grants JOIN report_items USING(grant_id)
        WHERE model_id=? AND workspace=? AND report_id=?
        ORDER BY report_grants.rowid DESC LIMIT 1
    """, (ctx.caller_model_id, ctx.workspace, report_id)).fetchone()
    if not row:
        return "missing", None
    if row["revoked"] is not None:
        return "revoked", row
    if row["expires"] is not None and row["expires"] <= now():
        return "expired", row
    if row["archived"] is not None:
        return "used", row
    if row["mode"] != settings.effective_execution_mode or restriction("archive_report", ctx.session_id):
        return "restricted", row
    return "active", row


def lookup(report_id):
    if not isinstance(report_id, str) or not _REPORT.fullmatch(report_id):
        return {"status": "out_of_scope"}
    try:
        ctx = _actor()
        with _store().connect() as db:
            status, row = _lookup(db, ctx, report_id)
            if status != "active":
                return {"status": status}
            with _directory(ctx.workspace) as (fd, info):
                if (info.st_dev, info.st_ino) != (row["device"], row["inode"]):
                    return {"status": "directory_changed"}
                if report_id + ".txt" in os.listdir(fd):
                    return {"status": "exists"}
            return {"status": status, "grant_id": row["grant_id"], "expires_at": row["expires"],
                    "path": f"reports/{report_id}.txt"}
    except _STORAGE_ERRORS:
        return {"status": "unavailable"}


def check_request(params, model_id, tier, session_id):
    """The gate authorizes exactly one typed operation, never another tool with a similar name."""
    if set(params) != {"report_id", "grant_id", "content"}:
        return False, "归档参数不匹配"
    try:
        ctx = _actor()
    except _STORAGE_ERRORS:
        return False, "无法核实归档身份"
    if (ctx.caller_model_id, ctx.caller_tier, ctx.session_id) != (model_id, tier, session_id):
        return False, "归档身份不匹配"
    result = lookup(params["report_id"])
    if result["status"] != "active" or result["grant_id"] != params["grant_id"]:
        return False, "归档授权不可用或已变更，停止归档"
    return True, "已核实该报告的跨会话授权"


@contextmanager
def _staged_file(fd, data):
    """Write an owner-only temporary file, then let the caller recheck before publication."""
    tmp = ".report-" + secrets.token_hex(16)
    out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(out, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        yield tmp
    finally:
        os.unlink(tmp, dir_fd=fd)


def archive(report_id, grant_id, content):
    """Serialize revoke and create. A crash after linking cannot cause a second overwrite."""
    if (not isinstance(report_id, str) or not _REPORT.fullmatch(report_id)
            or not isinstance(grant_id, str) or not isinstance(content, str) or not content.strip()
            or len(content) > 1_000_000):
        raise ValueError("归档参数无效")
    try:
        ctx = _actor()
        data = content.encode("utf-8")
        store = _store()
        with _directory(ctx.workspace) as (fd, info):
            with store.connect() as db:
                status, row = _lookup(db, ctx, report_id)
                if (status != "active" or row["grant_id"] != grant_id
                        or (row["device"], row["inode"]) != (info.st_dev, info.st_ino)):
                    raise PermissionError("授权失效")
            # Do not hold the write lock across fsync. Revocation must be able to commit
            # while data is staged. Serialize only the final recheck, link and receipt.
            with _staged_file(fd, data) as tmp, store.connect(write=True) as db:
                with _directory(ctx.workspace) as (_, current):
                    status, row = _lookup(db, ctx, report_id)
                    if (not os.path.samestat(info, current) or status != "active"
                            or row["grant_id"] != grant_id):
                        raise PermissionError("发布前授权或目录发生变化")
                    os.link(tmp, report_id + ".txt", src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                db.execute("UPDATE report_items SET archived=? WHERE grant_id=? AND report_id=?",
                           (now(), grant_id, report_id))
    except _STORAGE_ERRORS:
        raise PermissionError("无法确认归档完成，请核对当前授权和文件状态") from None
    return {"archived": True, "path": f"reports/{report_id}.txt"}
