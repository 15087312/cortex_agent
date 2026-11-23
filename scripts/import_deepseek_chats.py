#!/usr/bin/env python3
"""把 DeepSeek 导出的对话记录导入 cortex 会话库。

数据来源：DeepSeek「导出全部对话」里的 ``chat_sessions/*.json``。
每个 JSON 是 ``{id, title, inserted_at, updated_at, current_message_id, messages}``，
消息按 ``parent_id`` 组成树（重新生成会分叉），这里只导入
``current_message_id`` 所在分支 —— 也就是用户实际看到的对话。

映射关系：
  USER      / REQUEST                 → role=user
  ASSISTANT / THINK                   → role=thought, tier=large（前端显示为回复下方的深度思考）
  ASSISTANT / RESPONSE                → role=assistant, tier=large
  ASSISTANT / TEMPLATE_RESPONSE       → role=assistant（平台拒答模板，保留历史原貌）
  CONTENT_RISK / TOOL_SEARCH / TOOL_OPEN → 不单独成消息（属于 UI 提示/搜索过程）
  FILE                                → 记入对应用户消息的 metadata.attachments

用法：
  python scripts/import_deepseek_chats.py --dir ~/Downloads/deepseek/chat_sessions
  python scripts/import_deepseek_chats.py --dir ... --dry-run     # 只打印计划
  python scripts/import_deepseek_chats.py --dir ... --replace     # 已导入的会话重建
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from modules.database.connection import get_db_manager  # noqa: E402
from modules.database.chat_models import (  # noqa: E402
    ChatSession, ChatMessage, SessionContextSummary,
)


# @link:block FnScriptsImportDeepseekChatsParseTs_80ee79 = Structure
def parse_ts(value):
    """DeepSeek ISO 时间（UTC，带 Z）→ naive UTC datetime（与本项目 DB 一致）。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


# @link:block FnScriptsImportDeepseekChatsActiveChain_1707be = Structure
def active_chain(doc):
    """沿 current_message_id → parent_id 回溯，返回正序的当前分支消息。"""
    msgs = doc.get("messages") or []
    by_id = {m.get("id"): m for m in msgs if m.get("id") is not None}
    node = by_id.get(doc.get("current_message_id"))
    if node is None:
        # 兜底：没有当前指针时按插入时间导入全部（少见）
        return sorted(msgs, key=lambda m: parse_ts(m.get("inserted_at")) or datetime.min)
    chain, seen = [], set()
    while node is not None and node.get("id") not in seen:
        seen.add(node.get("id"))
        chain.append(node)
        parent = node.get("parent_id")
        node = by_id.get(parent) if parent is not None else None
    chain.reverse()
    return chain


# @link:block FnScriptsImportDeepseekChatsFragments_9f2ee4 = Structure
def _fragments(msg, ftype):
    return [f for f in (msg.get("fragments") or []) if f.get("type") == ftype]


# @link:block FnScriptsImportDeepseekChatsJoinFragments_361001 = Structure
def _join_fragments(msg, ftype):
    parts = [
        (f.get("content") or "").strip()
        for f in _fragments(msg, ftype)
        if (f.get("content") or "").strip()
    ]
    return "\n\n".join(parts)


# @link:block FnScriptsImportDeepseekChatsBuildRows_093103 = Structure
def build_rows(doc):
    """当前分支 → [(role, content, tier, metadata, source_ts, round_num)]"""
    rows = []
    round_num = 0
    for msg in active_chain(doc):
        role = (msg.get("role") or "").upper()
        ts = parse_ts(msg.get("inserted_at")) or datetime(1970, 1, 1)
        status = msg.get("status") or ""

        if role == "USER":
            round_num += 1
            content = _join_fragments(msg, "REQUEST")
            meta = {}
            files = []
            for frag in _fragments(msg, "FILE"):
                files.extend(frag.get("files") or [])
            if files:
                meta["attachments"] = [
                    {
                        "name": f.get("file_name") or "",
                        "size": f.get("file_size") or 0,
                        "is_image": bool(f.get("is_image")),
                    }
                    for f in files
                ]
            if content:
                rows.append(("user", content, "", meta, ts, round_num))

        elif role == "ASSISTANT":
            # 思考过程：挂到随后的回复气泡里（前端 classifyThinking 认 source=reasoning）
            think = _join_fragments(msg, "THINK")
            if think:
                rows.append((
                    "thought", think, "large",
                    {"source": "reasoning", "entry_type": "thinking"}, ts, round_num,
                ))
            # 正式回复 / 平台拒答模板二选一（both 出现时以 RESPONSE 为准）
            content = _join_fragments(msg, "RESPONSE") or _join_fragments(msg, "TEMPLATE_RESPONSE")
            meta = {}
            if status and status != "FINISHED":
                meta["deepseek_status"] = status
            if content:
                rows.append(("assistant", content, "large", meta, ts, round_num))

    # THINK 与 RESPONSE 同属一条 DeepSeek 消息、时间戳相同；逐行加 1µs 保证
    # (created_at, id) 分页顺序稳定，思考一定排在回复之前。
    out, prev = [], None
    for role, content, tier, meta, ts, rn in rows:
        if prev is not None and ts <= prev:
            ts = prev + timedelta(microseconds=1)
        prev = ts
        out.append((role, content, tier, meta, ts, rn))
    return out


# @link:block FnScriptsImportDeepseekChatsImportFile_cd5c98 = Structure
def import_file(path, db, replace=False, dry_run=False):
    doc = json.loads(path.read_text(encoding="utf-8"))
    orig_id = str(doc.get("id") or "").strip()
    if not orig_id:
        return "skip", f"{path.name}: 缺少 id"

    sid = f"ds_{orig_id}"
    title = (doc.get("title") or "").strip()[:200] or "DeepSeek 对话"
    created = parse_ts(doc.get("inserted_at")) or datetime.now(timezone.utc).replace(tzinfo=None)
    updated = parse_ts(doc.get("updated_at")) or created
    rows = build_rows(doc)

    with db.get_session() as s:
        existing = s.query(ChatSession).filter_by(session_id=sid).first()
        if existing and not replace:
            return "exists", f"{path.name}: 「{title}」已导入（{existing.message_count} 行），跳过"
        if dry_run:
            span = f"{created:%Y-%m-%d %H:%M} → {updated:%Y-%m-%d %H:%M}"
            return "plan", f"{path.name}: 「{title}」{len(rows)} 行  {span}"

        if existing:
            s.query(ChatMessage).filter_by(session_id=sid).delete()
            # 重建会话时旧滚动摘要必须一起删，否则水位线会指向已不存在的旧消息
            s.query(SessionContextSummary).filter_by(session_id=sid).delete()
            s.delete(existing)
            s.flush()

        s.add(ChatSession(
            session_id=sid,
            title=title,
            created_at=created,
            last_active=updated,
            message_count=len(rows),
            is_active=True,
            execution_mode="edit",
            metadata_json=json.dumps({
                "source": "deepseek",
                "original_id": orig_id,
                "original_title": doc.get("title") or "",
            }, ensure_ascii=False),
        ))
        for role, content, tier, meta, ts, rn in rows:
            s.add(ChatMessage(
                session_id=sid,
                role=role,
                content=content[:50000],
                created_at=ts,
                round_num=rn,
                tier=tier,
                metadata_json=json.dumps(meta or {}, ensure_ascii=False),
            ))
    return "imported", f"{path.name}: 「{title}」{len(rows)} 行"


# @link:block FnScriptsImportDeepseekChatsMain_313562 = Structure
def main():
    ap = argparse.ArgumentParser(description="导入 DeepSeek 导出的对话记录到 cortex 会话库")
    ap.add_argument("--dir", default="~/Downloads/deepseek/chat_sessions",
                    help="chat_sessions 目录（默认 ~/Downloads/deepseek/chat_sessions）")
    ap.add_argument("--replace", action="store_true", help="已导入的会话先删后导（默认跳过）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不写库")
    args = ap.parse_args()

    src = Path(args.dir).expanduser()
    if not src.is_dir():
        print(f"目录不存在: {src}")
        return 2
    files = sorted(src.glob("*.json"))
    if not files:
        print(f"没有找到 JSON: {src}")
        return 2

    db = get_db_manager()
    db.initialize()

    counts = {"imported": 0, "exists": 0, "plan": 0, "skip": 0}
    for path in files:
        try:
            kind, line = import_file(path, db, replace=args.replace, dry_run=args.dry_run)
        except Exception as e:  # 单文件失败不影响其它文件
            kind, line = "skip", f"{path.name}: 失败 {e}"
        counts[kind] = counts.get(kind, 0) + 1
        print(f"[{kind}] {line}")

    print(f"\n完成：导入 {counts['imported']}，已存在 {counts['exists']}，"
          f"计划 {counts['plan']}，跳过 {counts['skip']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
