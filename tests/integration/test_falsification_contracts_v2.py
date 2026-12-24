"""按 docs/CONVENTIONS.md 第 4 节新增的证伪式契约回归测试（反假绿、真实组件、隔离环境）。

每条测试均标注：
- 证伪命题：试图寻找哪个违反独立业务契约的反例
- 变异自检：什么样的错误实现会被本测试直接抓出
"""
from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient


# ── 1. Skydive 坐标校验 Fail-Closed 契约（无 allowed_region） ───────────

def test_skydive_illegal_coordinates_rejected_without_allowed_region():
    """
    证伪命题：未配置 allowed_region 时，缺配对 / bool / NaN / Inf / 非数值坐标仍会被拒绝。
    变异自检：若 check_region 在 `if not region: return GuardVerdict(allowed=True)` 处早退，
              或漏判 `isinstance(vx, bool)`，本测试立即失败。
    """
    from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard

    guard = PrivacyAndRiskGuard(allowed_region=None, allowed_region_ratio=None)
    bad_payloads = [
        {"x": True, "y": 10},
        {"x": 10, "y": False},
        {"x": float("nan"), "y": 10},
        {"x": 10, "y": float("inf")},
        {"x": float("-inf"), "y": 10},
        {"x": "100", "y": 10},
        {"x": 100},  # 缺 y 配对
        {"y": 100},  # 缺 x 配对
    ]
    for payload in bad_payloads:
        verdict = guard.check_region(payload)
        assert verdict.allowed is False, f"非法坐标未被 Fail-Closed 拒绝: {payload} -> {verdict}"
        assert verdict.code == "INVALID_COORDS", f"错误码应为 INVALID_COORDS: {payload} -> {verdict}"


# ── 2. Skydive 隐私守卫白名单防伪造与未核实身份 Fail-Closed ─────────────

def test_skydive_privacy_guard_rejects_spoofed_and_unverified_identity():
    """
    证伪命题：
    1) 已携带第 3 槽位（bundle/proc）但为空时，严禁降级按显示名放行（APP_IDENTITY_UNVERIFIED）；
    2) Fake Chrome / Chrome Helper 不得凭子串匹配绕过 Chrome 白名单；
    3) 敏感应用黑名单（如 1Password）即使在白名单场景下也必须 Fail-Closed 拦截。
    变异自检：若 _matches_allowed_app 改回子串匹配，或漏检 `len(window) >= 3 and not bundle_or_proc`，
              本测试立即失败。
    """
    from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard

    guard = PrivacyAndRiskGuard(allowed_apps=["Google Chrome"])

    # 3 元组但身份为空 → Fail-Closed
    v_unverified = guard.check_window(("Google Chrome", "Docs", ""))
    assert v_unverified.allowed is False
    assert v_unverified.code == "APP_IDENTITY_UNVERIFIED"

    # 伪造显示名为 Google Chrome 但 Bundle ID 不符 → 拦截
    v_spoof = guard.check_window(("Google Chrome", "Login", "com.evil.fakechrome"))
    assert v_spoof.allowed is False
    assert v_spoof.code == "APP_OUT_OF_SCOPE"

    # 辅助进程 / 名称伪造 → 拦截
    v_helper = guard.check_window(("Chrome Helper", "Render", ""))
    assert v_helper.allowed is False

    # 真实敏感黑名单窗口 → 即使白名单匹配也拦截
    v_blocked = guard.check_window(("Google Chrome", "1Password Extension", "com.google.Chrome"))
    assert v_blocked.allowed is False
    assert v_blocked.code == "PRIVACY_BLOCKED_APP"

    # 真实官方 Chrome 正常窗口 → 放行
    v_ok = guard.check_window(("Google Chrome", "Example", "com.google.Chrome"))
    assert v_ok.allowed is True


# ── 3. API 鉴权 Fail-Closed 与错误响应脱敏 ──────────────────────────────

def test_api_auth_fail_closed_and_error_sanitization(monkeypatch):
    """
    证伪命题：
    1) 配置 SIMPLE_API_KEY 后，受保护接口在缺失/错误 Key 时必须返回 401，不可因参数变化绕过；
    2) 401 响应体不得泄露真实 API Key 明文或 Python traceback。
    变异自检：若中间件漏校验、接受空字符串 Key、或在错误详情中回显密钥，本测试立即失败。
    """
    import api.main as api_main
    from config.settings import settings

    secret = "super-secret-falsification-key-9x"
    monkeypatch.setattr(settings, "SIMPLE_API_KEY", secret)
    monkeypatch.setattr(api_main, "_SIMPLE_API_KEY", secret)

    client = TestClient(api_main.app, raise_server_exceptions=False)
    for bad_headers in ({}, {"X-API-Key": ""}, {"X-API-Key": "wrong-key"}):
        resp = client.get("/stream/sessions/s-auth-check/events", headers=bad_headers)
        assert resp.status_code == 401, f"错误凭据未被拦截: headers={bad_headers} status={resp.status_code}"
        text = resp.text
        assert secret not in text, "401 响应泄露了真实 SIMPLE_API_KEY"
        assert "Traceback (most recent call last)" not in text, "401 响应泄露了堆栈信息"


# ── 4. 桌宠记忆隔离与损坏 deleted_facts.json 容错契约 ───────────────────

def test_skydive_pet_memory_corrupt_deleted_ids_and_concurrent_writes(tmp_path):
    """
    证伪命题：
    1) deleted_facts.json 损坏（非法 JSON）时，读取不得崩溃且应备份原文件；
    2) 并发 add_fact 写入后，所有事实 ID 必须严格唯一且零丢失。
    变异自检：若 _load_deleted_ids 未捕获损坏并直接抛异常，或 add_fact 缺少写锁导致 ID 碰撞/丢行，
              本测试立即失败。
    """
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory

    mem = SkydivePetMemory(runs_dir=tmp_path / "pet_mem_falsify")
    st = mem.history_store(persona_id=7)
    st.session_dir.mkdir(parents=True, exist_ok=True)
    deleted_file = mem._deleted_path(7)
    deleted_file.write_text("{corrupt json", encoding="utf-8")

    ids = mem._load_deleted_ids(7)
    assert ids == set()
    assert deleted_file.with_suffix(".json.bak").is_file()

    def _write(i: int) -> dict:
        return mem.add_fact(7, "fact", f"并发测试事实-{i}-中文🌟")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_write, range(24)))

    written_ids = [r["id"] for r in results]
    assert len(written_ids) == len(set(written_ids)) == 24, f"并发写入发生 ID 碰撞: {written_ids}"

    facts = mem.list_facts(persona_id=7, limit=100)
    assert len(facts) == 24, f"并发写入存在丢失: 实际 {len(facts)}"
    assert {f["id"] for f in facts} == set(written_ids)


# ── 5. 桌宠 API 不同人设记忆统计严格隔离 ────────────────────────────────

def test_skydive_pet_memory_persona_isolation(tmp_path):
    """
    证伪命题：写入人设 1 的事实与删除操作绝不得影响人设 2 的 stats / list_facts / list_events。
    变异自检：若存储路径未按 persona_id 隔离或共享缓存键，本测试立即失败。
    """
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory

    mem = SkydivePetMemory(runs_dir=tmp_path / "iso")
    f1 = mem.add_fact(1, "fact", "只属于人设一的秘密")
    assert mem.stats(1)["facts"] == 1
    assert mem.stats(2)["facts"] == 0
    assert mem.list_facts(2) == []

    assert mem.delete_fact(2, f1["id"]) is False
    assert mem.stats(1)["facts"] == 1


# ── 6. 数据库真实临时 SQLite 会话事件序与 after_seq 边界 ────────────────

def test_session_events_real_sqlite_after_seq_and_unicode(tmp_path, monkeypatch):
    """
    证伪命题：使用真实 SQLite 时，after_seq 边界、SQL 通配符注入 payload、中文/Emoji 多字节内容
    不应引发异常、重复返回或漏数据。
    变异自检：若 SQL 拼接未参数化或 list_events 误用 `>=` 而非 `>`，本测试立即失败。
    """
    import modules.database.connection as conn
    import modules.database.session_events as se

    monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "ev_falsify.db"))
    monkeypatch.setattr(conn, "_db_manager", None)
    monkeypatch.setattr(conn, "_db_manager_lock", threading.RLock())
    dm = conn.get_db_manager()
    dm.initialize()
    monkeypatch.setattr(se, "get_db_manager", lambda: dm)
    se.reset_session_event_repo()
    try:
        repo = se._default_session_event_repo()
        tricky_payloads = [
            "%' OR '1'='1'; DROP TABLE session_events; --",
            "中文多字节🚀🔥\n第二行\t制表符",
            "",
        ]
        seqs = []
        for idx, text in enumerate(tricky_payloads):
            seq = repo.append(
                "s_sql",
                type="message",
                event="message",
                content=text,
                data={"idx": idx},
            )
            seqs.append(seq)
        assert seqs == sorted(seqs) and len(set(seqs)) == 3

        tail = repo.list_events("s_sql", after_seq=seqs[0])
        assert [e["_seq"] for e in tail] == seqs[1:], "after_seq 必须严格使用 > 排除边界本身"
        assert [e["content"] for e in tail] == tricky_payloads[1:]
        assert repo.list_events("s_sql", after_seq=seqs[-1] + 999) == []
    finally:
        se.reset_session_event_repo()


# ── 7. 异常边界：SkydivePetMemory 空/非法 query 检索不崩溃 ───────────────

def test_skydive_pet_memory_retrieve_edge_cases(tmp_path):
    """
    证伪命题：中文整句、纯空白、特殊正则字符 query 检索时不得抛出 re.error 或返回超限结果。
    变异自检：若查询逻辑直接把用户输入拼进 `re.compile(query)`，本测试立即失败。
    """
    from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory

    mem = SkydivePetMemory(runs_dir=tmp_path / "ret")
    mem.add_fact(1, "fact", "主人喜欢喝乌龙茶")
    mem.add_fact(1, "fact", "明天下午三点开会")
    mem.add_fact(1, "fact", "正则特殊字符 [a-z]+ (test)")

    for q in ["", "   ", "[unclosed", "(?P<bad", "喜欢乌龙茶吗", "a*b+c?"]:
        res = asyncio.run(mem.retrieve(query=q, max_results=2, persona_id=1))
        assert isinstance(res, list)
        assert len(res) <= 2
