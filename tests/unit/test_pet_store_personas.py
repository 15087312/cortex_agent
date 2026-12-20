"""PetStore 人设 + 按人设隔离的会话历史。"""
import pytest

from modules.desktop_pet.store import PetStore


@pytest.fixture
def store(tmp_path):
    return PetStore(str(tmp_path / "pet.db"))


def test_fresh_db_seeds_default_persona(store):
    personas = store.list_personas()
    assert len(personas) == 1
    assert store.get_active_persona_id() == personas[0]["id"]
    assert personas[0]["prompt"]


def test_add_switch_and_history_isolation(store):
    p1 = store.get_active_persona_id()
    cat = store.add_persona("猫娘", "你是猫娘")
    assert cat and cat["id"] != p1

    store.add_history("user", "默认人设的消息")
    store.add_history("assistant", "默认回复")
    assert [m["content"] for m in store.get_history()] == ["默认人设的消息", "默认回复"]

    store.set_active_persona(cat["id"])
    assert store.get_history() == []  # 新会话从空开始
    store.add_history("user", "猫娘你好")
    store.add_history("assistant", "喵")
    assert [m["content"] for m in store.get_history()] == ["猫娘你好", "喵"]

    store.set_active_persona(p1)
    assert [m["content"] for m in store.get_history()] == ["默认人设的消息", "默认回复"]
    assert store.get_history(persona_id=cat["id"])[0]["content"] == "猫娘你好"


def test_clear_history_only_current_persona(store):
    p1 = store.get_active_persona_id()
    p2 = store.add_persona("猫娘", "你是猫娘")
    store.add_history("user", "p1")
    store.set_active_persona(p2["id"])
    store.add_history("user", "p2")

    store.clear_history()
    assert store.get_history() == []
    store.set_active_persona(p1)
    assert store.get_history()[0]["content"] == "p1"


def test_update_active_persona_syncs_config_prompt(store):
    pid = store.get_active_persona_id()
    updated = store.update_persona(pid, {"prompt": "新提示词"})
    assert updated["prompt"] == "新提示词"
    assert store.get_config()["persona"] == "新提示词"


def test_delete_persona_removes_history_and_keeps_last(store):
    p1 = store.get_active_persona_id()
    p2 = store.add_persona("猫娘", "你是猫娘")
    store.set_active_persona(p2["id"])
    store.add_history("user", "只有猫娘")

    assert store.delete_persona(p2["id"]) is True
    assert store.get_persona(p2["id"]) is None
    assert store.get_history(persona_id=p2["id"]) == []
    assert store.get_active_persona_id() == p1

    assert store.delete_persona(p1) is False  # 最后一个人设不可删


def test_duplicate_persona_name_rejected(store):
    store.add_persona("猫娘", "a")
    assert store.add_persona("猫娘", "b") is None
    assert store.add_persona(" 猫娘 ", "b") is None


def test_rename_persona_keeps_prompt_and_active(store):
    """新页面允许改名：改名不能顺手把提示词/启用状态改掉（旧页面的坑）"""
    pid = store.get_active_persona_id()
    before = store.get_persona(pid)
    renamed = store.update_persona(pid, {"name": "新名字"})
    assert renamed["name"] == "新名字"
    assert renamed["prompt"] == before["prompt"]
    assert store.get_active_persona_id() == pid
    assert store.get_config()["persona"] == before["prompt"]


def test_rename_to_existing_name_rejected(store):
    store.add_persona("猫娘", "a")
    pid = store.get_active_persona_id()
    assert store.update_persona(pid, {"name": "猫娘"}) is None
    assert store.get_persona(pid)["name"] == "默认人设"
    # 大小写/空白视为同名
    assert store.update_persona(pid, {"name": " 猫娘 "}) is None


def test_manual_memory_isolated_per_persona(store):
    p1 = store.get_active_persona_id()
    p2 = store.add_persona("猫娘", "你是猫娘")
    store.add_memory("fact", "属于默认人设")
    store.set_active_persona(p2["id"])
    store.add_memory("fact", "属于猫娘")
    assert [m["text"] for m in store.list_memory()] == ["属于猫娘"]
    store.set_active_persona(p1)
    assert [m["text"] for m in store.list_memory()] == ["属于默认人设"]
    assert [m["text"] for m in store.search_memory(persona_id=p2["id"])] == ["属于猫娘"]


def test_delete_persona_removes_manual_memory(store):
    p2 = store.add_persona("猫娘", "你是猫娘")
    store.set_active_persona(p2["id"])
    store.add_memory("fact", "只有猫娘")
    store.delete_persona(p2["id"])
    assert store.list_memory(persona_id=p2["id"]) == []


def test_memory_extract_counter_per_persona(store):
    """记忆提炼按人设累计对话轮次，达阈值后重置并推进水位线。"""
    # 人设 1 累计三轮
    for hid in (10, 11, 12):
        assert store.bump_memory_extract_count(1, hid) == (hid - 9)
    assert store.get_memory_extract_state(1)["pending_count"] == 3
    # 去重列独立记录 12，已提炼水位线 last_history_id 仍保持 0（不跳过未提炼历史）
    assert store.get_memory_extract_state(1)["last_counted_history_id"] == 12
    assert store.get_memory_extract_state(1)["last_history_id"] == 0
    # 重复/更旧的 id 不重复计数
    assert store.bump_memory_extract_count(1, 12) == 3
    assert store.bump_memory_extract_count(1, 9) == 3
    # 人设 2 独立计数
    assert store.bump_memory_extract_count(2, 20) == 1
    assert store.get_memory_extract_state(2)["pending_count"] == 1
    # 重置后清零并推进水位线
    store.reset_memory_extract_count(1, last_history_id=12)
    st = store.get_memory_extract_state(1)
    assert st["pending_count"] == 0
    assert st["last_history_id"] == 12
    assert st["last_extract_time"] is not None


def test_get_history_after_id(store):
    """按水位线取未提炼对话（id 严格大于 after_id）。"""
    store.add_history("user", "问1", persona_id=1)   # id 1
    a2 = store.add_history("assistant", "答1", persona_id=1)  # id 2
    a3 = store.add_history("user", "问2", persona_id=1)  # id 3
    rows = store.get_history_after_id(1, after_id=a2)
    assert [r["id"] for r in rows] == [a3]
    assert rows[0]["content"] == "问2"


def test_auto_speak_config_roundtrip(store):
    """auto_speak 是可配置开关，默认关闭，写读都按 bool。"""
    assert store.get_config()["auto_speak"] is False
    assert store.update_config({"auto_speak": True})["auto_speak"] is True
    assert store.get_config()["auto_speak"] is True
    assert store.update_config({"auto_speak": False})["auto_speak"] is False


def test_tools_whitelist_config_roundtrip(store):
    """tools_whitelist 存 JSON 列表，回读为 list；空=默认白名单。"""
    from modules.desktop_pet.react_loop import CustomLoop
    # 默认：空 → 回退默认白名单
    default = store.get_config()["tools_whitelist"]
    assert default == sorted(CustomLoop.PET_TOOL_WHITELIST)
    # 设置自定义列表
    chosen = ["web_search", "read_text_file", "list_directory"]
    out = store.update_config({"tools_whitelist": chosen})
    assert out["tools_whitelist"] == chosen
    assert store.get_config()["tools_whitelist"] == chosen
    # 清空 → 回退默认
    store.update_config({"tools_whitelist": []})
    assert store.get_config()["tools_whitelist"] == sorted(CustomLoop.PET_TOOL_WHITELIST)


def test_pet_readonly_tools_are_query_only():
    """桌宠新增的只读工具必须确实是 LOW/query 类：pet 角色只被允许 query，
    把 mutation/admin 工具放进白名单只会在安全门控处失败。"""
    from modules.desktop_pet.react_loop import CustomLoop
    from infra.tool_manager.tool_registry import ToolRegistry

    readonly = {
        "read", "directory_tree", "git_status", "git_diff",
        "knowledge_list", "knowledge_search",
        "find_definition", "find_references", "get_function_signature",
        "list_dependencies", "mcp_discover", "mcp_server_status",
        "blackboard_history", "memory_match", "memory_score", "tools_search",
    }
    assert readonly <= CustomLoop.PET_TOOL_WHITELIST
    for name in readonly:
        info = ToolRegistry.get_tool(name)
        assert info is not None, f"{name} 未注册"
        assert info.risk_level == "LOW", f"{name} 不是 LOW 风险"
        assert info.category == "query", f"{name} 不是 query 类"


def test_allowed_tools_from_config():
    """CustomLoop._allowed_tools：配置白名单必须与 PET_TOOL_WHITELIST 取交集（防越权），sleep 始终允许。"""
    from modules.desktop_pet.react_loop import CustomLoop
    assert CustomLoop._allowed_tools({
        "self_exploration_enabled": True,
        "tools_whitelist": ["read", "exec_command"],
    }) == {"read", "sleep"}
    assert CustomLoop._allowed_tools({
        "self_exploration_enabled": True,
        "tools_whitelist": [],
    }) == set(CustomLoop.PET_TOOL_WHITELIST)
    assert CustomLoop.PET_TOOL_WHITELIST <= CustomLoop._allowed_tools({
        "self_exploration_enabled": True,
    })


def test_exploration_tools_disabled_without_opt_in():
    """自主探索关闭时，探索类工具即使被勾选也不进入运行期白名单；基础工具保留。"""
    from modules.desktop_pet.react_loop import CustomLoop
    allowed = CustomLoop._allowed_tools({
        "self_exploration_enabled": False,
        "tools_whitelist": ["read", "web_search", "calc", "understand_screen"],
    })
    assert allowed == {"calc", "sleep"}
    default_allowed = CustomLoop._allowed_tools({"tools_whitelist": []})
    assert not (default_allowed & CustomLoop.EXPLORATION_TOOLS)
    assert "calc" in default_allowed
    assert "sleep" in default_allowed
    assert "event_query" not in default_allowed
    assert "blackboard_history" not in default_allowed


def test_self_exploration_config_roundtrip(store):
    """self_exploration_enabled 默认关闭，写读都按 bool；隐私优先。"""
    assert store.get_config()["self_exploration_enabled"] is False
    assert store.update_config({"self_exploration_enabled": True})["self_exploration_enabled"] is True
    assert store.get_config()["self_exploration_enabled"] is True
    assert store.update_config({"self_exploration_enabled": False})["self_exploration_enabled"] is False
