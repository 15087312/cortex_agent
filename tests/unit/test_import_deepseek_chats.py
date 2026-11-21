"""scripts/import_deepseek_chats.py — DeepSeek 导出记录导入"""
import json
import threading

import pytest

import modules.database.connection as conn
from modules.database.chat_models import ChatMessage, ChatSession
import scripts.import_deepseek_chats as imp


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "sess.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    return dm


def _doc():
    return {
        "id": "abc-123",
        "title": "测试对话",
        "inserted_at": "2026-10-01T10:00:00.000Z",
        "updated_at": "2026-10-01T10:05:00.000Z",
        "current_message_id": 5,
        "messages": [
            {
                "id": 1, "parent_id": None, "role": "USER", "status": "FINISHED",
                "inserted_at": "2026-10-01T10:00:00.000Z",
                "fragments": [{"type": "REQUEST", "content": "问一"}],
            },
            {
                "id": 2, "parent_id": 1, "role": "ASSISTANT", "status": "FINISHED",
                "inserted_at": "2026-10-01T10:00:10.000Z",
                "fragments": [
                    {"type": "THINK", "content": "想一"},
                    {"type": "RESPONSE", "content": "答一"},
                ],
            },
            {
                # 被重新生成掉的旁支：parent 指向 1，但不在 current 分支上
                "id": 3, "parent_id": 1, "role": "ASSISTANT", "status": "FINISHED",
                "inserted_at": "2026-10-01T10:00:20.000Z",
                "fragments": [{"type": "RESPONSE", "content": "废弃旁支"}],
            },
            {
                "id": 4, "parent_id": 2, "role": "USER", "status": "FINISHED",
                "inserted_at": "2026-10-01T10:01:00.000Z",
                "fragments": [
                    {"type": "REQUEST", "content": "问二"},
                    {"type": "FILE", "files": [{"file_name": "a.png", "file_size": 12, "is_image": True}]},
                ],
            },
            {
                "id": 5, "parent_id": 4, "role": "ASSISTANT", "status": "CONTENT_FILTER",
                "inserted_at": "2026-10-01T10:02:00.000Z",
                "fragments": [
                    {"type": "TEMPLATE_RESPONSE", "content": "抱歉，这不在回答范围内"},
                    {"type": "CONTENT_RISK", "content": "AI-generated"},
                ],
            },
        ],
    }


def _write(tmp_path, doc):
    p = tmp_path / "chat.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


def test_build_rows_只取当前分支并保留思考(tmp_path):
    rows = imp.build_rows(_doc())
    assert [r[0] for r in rows] == ["user", "thought", "assistant", "user", "assistant"]
    assert [r[1] for r in rows] == ["问一", "想一", "答一", "问二", "抱歉，这不在回答范围内"]
    # 思考排在回复前，且时间严格递增（同一条 DeepSeek 消息拆成两行）
    assert rows[1][3]["source"] == "reasoning"
    assert rows[1][4] < rows[2][4]
    assert all(rows[i][4] < rows[i + 1][4] for i in range(len(rows) - 1))
    # 附件进 metadata；旁支「废弃旁支」不出现
    assert rows[3][3]["attachments"][0]["name"] == "a.png"
    assert "废弃旁支" not in [r[1] for r in rows]


def test_import_file_写库且幂等(tmp_path, db):
    path = _write(tmp_path, _doc())
    kind, _ = imp.import_file(path, db)
    assert kind == "imported"

    kind, line = imp.import_file(path, db)
    assert kind == "exists" and "已导入" in line

    with db.get_session() as s:
        sess = s.query(ChatSession).filter_by(session_id="ds_abc-123").one()
        assert sess.title == "测试对话"
        assert sess.message_count == 5
        assert sess.last_active.isoformat() == "2026-10-01T10:05:00"
        rows = s.query(ChatMessage).filter_by(session_id="ds_abc-123").order_by(
            ChatMessage.created_at
        ).all()
        assert [r.role for r in rows] == ["user", "thought", "assistant", "user", "assistant"]
        assert json.loads(rows[3].metadata_json)["attachments"][0]["name"] == "a.png"
        assert json.loads(rows[4].metadata_json)["deepseek_status"] == "CONTENT_FILTER"


def test_import_file_replace_重建不重复(tmp_path, db):
    path = _write(tmp_path, _doc())
    assert imp.import_file(path, db)[0] == "imported"
    assert imp.import_file(path, db, replace=True)[0] == "imported"
    with db.get_session() as s:
        assert s.query(ChatSession).filter_by(session_id="ds_abc-123").count() == 1
        assert s.query(ChatMessage).filter_by(session_id="ds_abc-123").count() == 5


def test_dry_run_不写库(tmp_path, db):
    path = _write(tmp_path, _doc())
    kind, _ = imp.import_file(path, db, dry_run=True)
    assert kind == "plan"
    with db.get_session() as s:
        assert s.query(ChatSession).filter_by(session_id="ds_abc-123").count() == 0
