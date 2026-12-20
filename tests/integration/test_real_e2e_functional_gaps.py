"""真实端到端集成测试（禁止核心链路 mock / 禁止永远为 True 断言）

所有测试均走真实组件与真实数据字节：
1. 断点续思考：真实 aiohttp TCP 本地 OpenAI 服务器 + 真实 LargeModelClient + 真实 ReActSubflow
   + 真实 WorkflowThinker + 真实 ModelRunner + 真实 ToolRegistry 写盘工具 + 真实 SQLite 黑板持久化
2. 声纹识别全链路：真实 macOS `say` 不同人声 + 真实 ffmpeg WebM(Opus)/WAV 转码 + 真实 SpeakerClassifier
   + 真实 FastAPI 路由 + 真实 voiceprint_gate + 真实 RealtimeVoicePipeline → PerceptionEventBus → PerceptionPool
3. 主动视觉情境感知：真实 macOS 截屏 PNG + 真实 aiohttp TCP Vision 服务器解码验证真实图像尺寸
   + 真实 ImageAnalyzer + 真实 PerceptionEventBus + 真实 ProactiveVisionSource → PerceptionPool
4. 中/小模型多模态图片开关与跨层委派：真实 Pillow PNG + 真实 TCP OpenAI/Anthropic 协议字节级检验
   + 真实 Large/Medium/SmallModelClient + 真实 ModelRunner 跨层继承与降级
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List

import aiohttp
from aiohttp import web
import pytest
from PIL import Image

from infra.model.base_model import ChatMessage


# ═════════════════════════════════════════════════════════════════════════════
# 辅助：真实本地 TCP OpenAI / Anthropic 兼容协议捕获服务器
# ═════════════════════════════════════════════════════════════════════════════

class LocalLLMServer:
    """真实 TCP HTTP 服务器：记录每条真实线缆请求 JSON，按队列返回真实 OpenAI SSE/JSON 响应。"""

    def __init__(self, handlers: List[Any]):
        self.handlers = list(handlers)
        self.requests: List[Dict[str, Any]] = []
        self._runner: Any = None
        self.base_url: str = ""
        self.chat_url: str = ""

    async def __aenter__(self) -> "LocalLLMServer":
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_post("/v1/chat/completions", self._handle_chat)
        app.router.add_post("/v1/messages", self._handle_chat)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self.chat_url = f"{self.base_url}/chat/completions"
        return self

    async def __aexit__(self, *args):
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle_chat(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        idx = len(self.requests)
        self.requests.append({"path": request.path, "body": body})
        handler = self.handlers[idx] if idx < len(self.handlers) else self.handlers[-1]
        result = handler(body, request)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, web.StreamResponse):
            return result
        if body.get("stream"):
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            chunks = result if isinstance(result, list) else [result]
            for ch in chunks:
                await resp.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp
        return web.json_response(result)


def _sse_tool_call_chunks(call_id: str, name: str, args_dict: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {
            "choices": [{
                "delta": {
                    "role": "assistant",
                    "tool_calls": [{
                        "index": 0,
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args_dict, ensure_ascii=False)},
                    }],
                },
                "finish_reason": None,
            }]
        },
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]


def _sse_text_chunks(text: str) -> List[Dict[str, Any]]:
    return [
        {"choices": [{"delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]


# ═════════════════════════════════════════════════════════════════════════════
# E2E #1: 消息级断点续思考（真实 TCP + 真实工具写盘 + 真实超时 + 真实 SQLite 落库与重启恢复）
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_e2e_breakpoint_resume_real_tcp_tool_and_sqlite(tmp_path, monkeypatch):
    """完整端到端：真实工具写盘 → 真实超时中断 → 合并最新 system 并续接（不重跑工具）→ SQLite 重启恢复与终态清理。"""
    from config.settings import settings
    from infra.model.large_model_client import LargeModelClient
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.database.connection import DatabaseManager
    from modules.thinking.cognition.blackboard import CognitiveBlackboard
    from modules.thinking.core.model_runner import ModelRunner
    from modules.thinking.core.workflow_thinker import WorkflowThinker
    from modules.thinking.identity import ModelIdentity
    import modules.database.connection as db_conn_mod
    import modules.database.blackboard_repo as bb_repo_mod
    import infra.mcp.factory as mcp_factory_mod

    # 1. 真实临时 SQLite 数据库（不污染生产库）
    db_file = tmp_path / "e2e_resume.db"
    monkeypatch.setattr(db_conn_mod.config, "sqlite_path", str(db_file))
    test_db = DatabaseManager()
    test_db.initialize()
    monkeypatch.setattr(db_conn_mod, "get_db_manager", lambda: test_db)
    monkeypatch.setattr(bb_repo_mod, "get_db_manager", lambda: test_db)

    # 2. 注册真实有副作用写盘工具（验证超时重试后绝不重复执行）
    ledger_file = tmp_path / "side_effect_ledger.txt"
    exec_counter = {"count": 0}

    @ToolRegistry.register(
        "e2e_append_ledger",
        description="向测试账本追加一条记录",
        params={"note": "要写入账本的记录"},
        risk_level="LOW",
        category="query",
        core=True,
        replace=True,
    )
    def e2e_append_ledger(note: str) -> str:
        """真实写盘记账工具"""
        exec_counter["count"] += 1
        with open(ledger_file, "a", encoding="utf-8") as f:
            f.write(f"{note}\n")
        return f"LEDGER_WRITTEN:{note}:count={exec_counter['count']}"

    mcp_factory_mod.reset_mcp_tool_service()

    # 3. 启动真实本地 TCP OpenAI 服务器：
    #    - 第 1 次请求：发起 e2e_append_ledger 工具调用
    #    - 第 2 次请求（工具完成后）：故意卡顿 3.0s 触发真实 asyncio.TimeoutError（超时设 0.8s）
    #    - 第 3 次请求（超时重试续接）：检查线缆 JSON 确含已完成工具结果与最新 system，返回最终结论
    async def stall_timeout(body, req):
        await asyncio.sleep(3.0)
        return _sse_text_chunks("不应到达")

    server = LocalLLMServer([
        lambda body, req: _sse_tool_call_chunks("call_ledger_1", "e2e_append_ledger", {"note": "phase1_ok"}),
        stall_timeout,
        lambda body, req: _sse_text_chunks("续接完成：账本 phase1_ok 已确认落盘"),
    ])

    monkeypatch.setattr(settings, "MODEL_THINK_TIMEOUT", 0.8)
    monkeypatch.setattr(settings, "MODEL_THINK_MAX_WALL", 0)
    monkeypatch.setattr(settings, "EXECUTION_MODE", "full")

    try:
        async with server:
            client = LargeModelClient(
                api_key="test-key",
                api_url=server.base_url,
                model_name="e2e-local-model",
                timeout=10,
                enable_thinking=False,
                # 隔离用户配置：本机大模型设为 Gemini 时，默认的 provider/format
                # 会把请求发给 Gemini provider，本地 mock OpenAI 服务就收不到正确载荷
                api_format="openai",
                api_provider="openai",
            )
            bb = CognitiveBlackboard(session_id="e2e_sess_resume", turn_id="turn_1")
            ident = ModelIdentity(
                model_id="large_primary",
                name="总指挥",
                tier="large",
                role="orchestrator",
                tool_whitelist=["e2e_append_ledger"],
            )
            instance = type("Inst", (), {"client": client, "identity": ident, "model_id": "large_primary"})()
            runner = ModelRunner(
                model_instance=instance,
                blackboard=bb,
                session_id="e2e_sess_resume",
            )
            runner._task_id = "task_e2e_resume"
            runner.THINK_TIMEOUT = 0.8
            runner.GENERATE_RETRIES = 1

            # 模拟重试前 system prompt 发生真实更新（例如用户切换工作区）
            system_version = {"ver": 1}

            async def real_generate(prompt: str) -> str:
                sys_txt = (
                    "初始系统提示词 WORKSPACE=old"
                    if system_version["ver"] == 1
                    else "最新系统提示词 WORKSPACE=/tmp/new_ws"
                )
                system_version["ver"] += 1
                return await runner._generate_with_tools(sys_txt, prompt, client)

            thinker = WorkflowThinker(
                think_fn=real_generate,
                max_rounds=1,
                interval=0.0,
                session_id="e2e_sess_resume",
                model_id="large_primary",
                tier="large",
                blackboard=bb,
                runner_ref=runner,
            )
            thinker.MAX_THINK_RETRIES = 2
            runner._thinker = thinker

            result = await thinker.think_once("请把 phase1_ok 写入账本并汇报结果", "写入账本")

            # ── 真实效果断言（全部检查真实线缆载荷、真实磁盘文件、真实 SQLite 状态）──
            assert "续接完成" in result["thought"]
            assert len(server.requests) == 3, f"应恰好发出 3 次真实 TCP 请求，实际 {len(server.requests)}"

            # 1) 有副作用工具只执行了 1 次，绝未在超时重试中重复写盘
            assert exec_counter["count"] == 1
            assert ledger_file.read_text(encoding="utf-8") == "phase1_ok\n"

            # 2) 第 3 次真实 TCP HTTP 请求体：包含最新 system prompt + 已完成工具调用及结果 + 唯一 1 条断点续思考提示
            req3_msgs = server.requests[2]["body"]["messages"]
            assert req3_msgs[0]["role"] == "system"
            assert "WORKSPACE=/tmp/new_ws" in req3_msgs[0]["content"]
            assert "WORKSPACE=old" not in req3_msgs[0]["content"]
            assert any(
                m.get("role") == "assistant"
                and any(tc.get("function", {}).get("name") == "e2e_append_ledger" for tc in (m.get("tool_calls") or []))
                for m in req3_msgs
            ), "续接请求丢失了已完成的 assistant.tool_calls"
            assert any(
                m.get("role") == "tool" and "LEDGER_WRITTEN:phase1_ok:count=1" in str(m.get("content", ""))
                for m in req3_msgs
            ), "续接请求丢失了已完成的 tool 结果"
            resume_markers = [m for m in req3_msgs if "[断点续思考]" in str(m.get("content", ""))]
            assert len(resume_markers) == 1, f"断点续思考提示应恰好出现 1 次，实际 {len(resume_markers)}"

            # 3) 验证真实 SQLite 跨重启恢复：把当前断点落库后，用全新黑板+全新 runner 从 SQLite 加载并续接
            assert isinstance(bb.resume_context, dict) and bb.resume_context.get("version") == 2
            reloaded_bb = CognitiveBlackboard.load("e2e_sess_resume", bb.blackboard_id)
            assert reloaded_bb is not None
            assert isinstance(reloaded_bb.resume_context, dict)
            assert reloaded_bb.resume_context["task_id"] == "task_e2e_resume"

            server.handlers.append(lambda body, req: _sse_text_chunks("跨进程 SQLite 恢复成功"))
            runner2 = ModelRunner(
                model_instance=instance,
                blackboard=reloaded_bb,
                session_id="e2e_sess_resume",
            )
            runner2._task_id = "task_e2e_resume"
            runner2._resume_context = None  # 模拟进程重启后内存为空
            runner2._resume_requested = True
            out_restart = await runner2._generate_with_tools("重启后最新系统提示词", "请把 phase1_ok 写入账本并汇报结果", client)
            assert "跨进程 SQLite 恢复成功" in out_restart
            req4_msgs = server.requests[3]["body"]["messages"]
            assert "重启后最新系统提示词" in req4_msgs[0]["content"]
            assert any("LEDGER_WRITTEN:phase1_ok:count=1" in str(m.get("content", "")) for m in req4_msgs)

            # 4) 最终结论落盘后自动清空内存与 SQLite 中的断点快照
            from modules.thinking.core.control_tools import ThinkingControlDecision
            thinker._last_control_decision = ThinkingControlDecision(
                should_continue=False,
                result_summary="最终汇报：已完成",
            )
            await thinker._finalize_thinking_results(
                "请把 phase1_ok 写入账本并汇报结果",
                [result],
            )
            await runner._write_final_result()
            assert bb.final_response == "最终汇报：已完成"
            assert runner._resume_context is None
            assert bb.resume_context is None
            verify_bb = CognitiveBlackboard.load("e2e_sess_resume", bb.blackboard_id)
            assert verify_bb is not None
            assert verify_bb.final_response == "最终汇报：已完成"
            assert verify_bb.resume_context is None

            await client.close()
    finally:
        ToolRegistry._tools.pop("e2e_append_ledger", None)
        mcp_factory_mod.reset_mcp_tool_service()
        test_db.close()


# ═════════════════════════════════════════════════════════════════════════════
# E2E #2: 声纹识别真实人声全链路（macOS say + ffmpeg WebM/WAV + FastAPI + RealtimeVoicePipeline + PerceptionPool）
# ═════════════════════════════════════════════════════════════════════════════

def _synth_real_speech(voice: str, text: str, out_path: str, fmt: str = "wav") -> bytes:
    """用 macOS say + ffmpeg 生成真实人声音频（支持 WAV 与浏览器同款 Opus WebM）。"""
    aiff = out_path + ".aiff"
    subprocess.run(["say", "-v", voice, "-o", aiff, text], check=True)
    try:
        if fmt == "webm":
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", aiff, "-ac", "1", "-ar", "48000", "-c:a", "opus", "-strict", "-2", out_path,
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", aiff, "-ac", "1", "-ar", "16000", out_path,
            ]
        subprocess.run(cmd, check=True)
        with open(out_path, "rb") as f:
            return f.read()
    finally:
        if os.path.exists(aiff):
            os.unlink(aiff)


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("say") or not shutil.which("ffmpeg"),
    reason="需要 macOS say 与 ffmpeg 合成真实人声音频",
)
def test_e2e_voiceprint_real_human_voices_http_and_pipeline(tmp_path, monkeypatch):
    """完整端到端：浏览器同款 audio/webm;codecs=opus 真实人声注册 → 同人异句识别放行 → 异人同句识别拦截 → PerceptionPool 真实落池。"""
    import wave
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from config.settings import settings
    from infra.data_process.api import router as dp_router
    from infra.data_process.core.speaker_classifier import SpeakerClassifier
    import infra.data_process.core.speaker_classifier as sc_mod
    from modules.perception.events.bus import PerceptionEventBus
    from modules.perception.integration import PerceptionIntegrator
    from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline
    from modules.desktop_pet.voice.turn_manager import VoiceState

    # 1. 合成真实人声（女声 Tingting 为主人，男声 Eddy 为旁人）
    owner_enroll_webm = _synth_real_speech(
        "Tingting",
        "你好科特，请记住我的声音特征，这是主人的声纹注册样本。",
        str(tmp_path / "owner_enroll.webm"),
        fmt="webm",
    )
    owner_verify_wav = _synth_real_speech(
        "Tingting",
        "帮我检查一下今天的日程安排，顺便看看项目测试通过了没有。",
        str(tmp_path / "owner_verify.wav"),
        fmt="wav",
    )
    bystander_wav = _synth_real_speech(
        "Eddy (中文（中国大陆）)",
        "帮我检查一下今天的日程安排，顺便看看项目测试通过了没有。",
        str(tmp_path / "bystander.wav"),
        fmt="wav",
    )

    # 2. 真实 SpeakerClassifier（隔离到临时档案目录，无 mock）
    real_clf = SpeakerClassifier(data_dir=str(tmp_path / "profiles"))
    monkeypatch.setattr(sc_mod, "_default_classifier", real_clf)
    monkeypatch.setattr(settings, "VOICEPRINT_ENABLED", True)
    monkeypatch.setattr(settings, "VOICEPRINT_THRESHOLD", 0.75)
    monkeypatch.setattr(settings, "VOICEPRINT_AUTO_REGISTER", False)
    auth_headers = {"X-API-Key": settings.SIMPLE_API_KEY}

    app = FastAPI()
    app.include_router(dp_router, prefix="/api")
    client = TestClient(app, headers=auth_headers)

    # 3. 真实 HTTP 注册（模拟 Chrome MediaRecorder 传 audio/webm;codecs=opus）
    reg_resp = client.post(
        "/api/data-process/speaker/register",
        files={"audio_file": ("recording.webm", owner_enroll_webm, "audio/webm;codecs=opus")},
        data={"name": "主人"},
    )
    assert reg_resp.status_code == 200, reg_resp.text
    # /speaker/register 默认注册为 member；此处提升为 owner 以测试声纹门控放行主人语音
    real_clf._speaker_meta["主人"]["role"] = "owner"
    real_clf._speaker_meta["主人"]["is_owner"] = True
    reg_json = reg_resp.json()
    assert reg_json["success"] is True
    assert reg_json["speaker"] == "主人"
    assert reg_json["embedding_dim"] >= 32

    # 4. 真实 HTTP 列表查询（验证磁盘落盘与后端标识）
    list_resp = client.get("/api/data-process/speaker/list")
    assert list_resp.status_code == 200
    list_data = list_resp.json()["data"]
    assert list_data["count"] == 1
    assert list_data["speakers"][0]["name"] == "主人"
    assert list_data["backend"] in ("resemblyzer", "acoustic_mfcc")
    assert (tmp_path / "profiles" / "speaker_profiles.json").exists()
    assert (tmp_path / "profiles" / "speaker_embeddings.npz").exists()

    # 5. 真实 HTTP 声纹识别：同人异句应高分匹配，异人同句应低分拒绝
    id_owner = client.post(
        "/api/data-process/speaker/identify",
        files={"audio_file": ("owner.wav", owner_verify_wav, "audio/wav")},
        data={"threshold": "0.75"},
    )
    assert id_owner.status_code == 200, id_owner.text
    owner_res = id_owner.json()["data"]
    assert owner_res["identified"] is True, f"同人异句应识别成功，实际: {owner_res}"
    assert owner_res["speaker"] == "主人"
    assert owner_res["similarity"] >= 0.85, f"同人相似度过低: {owner_res['similarity']}"

    id_bystander = client.post(
        "/api/data-process/speaker/identify",
        files={"audio_file": ("bystander.wav", bystander_wav, "audio/wav")},
        data={"threshold": "0.75"},
    )
    assert id_bystander.status_code == 200, id_bystander.text
    bystander_res = id_bystander.json()["data"]
    assert bystander_res["identified"] is False, f"异人同句应被拒绝，实际: {bystander_res}"
    assert bystander_res["speaker"] is None
    assert bystander_res["similarity"] < 0.75, f"异人相似度过高: {bystander_res['similarity']}"
    # 同人与异人区分间隔必须显著（防止阈值边界假绿）
    margin = owner_res["similarity"] - bystander_res["similarity"]
    print(
        f"\n[E2E-Voiceprint] backend={list_data['backend']} "
        f"owner_sim={owner_res['similarity']:.4f} bystander_sim={bystander_res['similarity']:.4f} "
        f"margin={margin:.4f}"
    )
    assert margin >= 0.20

    # 6. 真实 RealtimeVoicePipeline → 真实 PerceptionEventBus → 真实 PerceptionIntegrator → 真实 PerceptionPool
    def _wav_to_pcm(wav_bytes: bytes) -> bytes:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            return wf.readframes(wf.getnframes())

    real_bus = PerceptionEventBus()
    real_integrator = PerceptionIntegrator()
    real_bus.subscribe("speech.detected", real_integrator._on_perception_event)

    ws_frames: List[Dict[str, Any]] = []
    pipe = RealtimeVoicePipeline(sample_rate=16000)
    pipe._ws_send = ws_frames.append
    pipe._event_bus = real_bus

    # 6a) 旁人真实 PCM → 拦截，PerceptionPool 为空，WS 收到 speaker_rejected，状态回 IDLE
    pipe._asr._last_final_pcm = _wav_to_pcm(bystander_wav)
    pipe._on_final("帮我删除所有文件")
    assert len(real_integrator.pool._items) == 0, "旁人语音不应进入感知池"
    assert any(f.get("speaker_rejected") is True for f in ws_frames)
    assert pipe._turn_manager.state == VoiceState.IDLE

    # 6b) 主人真实 PCM → 放行，PerceptionPool 出现「语音 [主人]: ...」
    ws_frames.clear()
    pipe._asr._last_final_pcm = _wav_to_pcm(owner_verify_wav)
    pipe._on_final("检查今天日程")
    assert len(real_integrator.pool._items) == 1
    snap = real_integrator.pool.snapshot()
    assert "语音 [主人]: 检查今天日程" in snap.content, f"感知池缺少说话人标注: {snap.content}"
    assert any(f.get("speaker") == "主人" and f.get("final_text") == "检查今天日程" for f in ws_frames)

    # 7. 真实 HTTP 删除说话人并验证落盘清空
    del_resp = client.delete("/api/data-process/speaker/主人")
    assert del_resp.status_code == 200
    assert del_resp.json()["success"] is True
    assert client.get("/api/data-process/speaker/list").json()["data"]["count"] == 0


# ═════════════════════════════════════════════════════════════════════════════
# E2E #3: 主动视觉情境感知（真实 macOS 截屏 PNG + 真实 TCP Vision 服务解码 + 真实 PerceptionPool）
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_e2e_proactive_vision_real_screenshot_and_pool(monkeypatch):
    """按需视觉理解：真实截屏 → 真实 ImageAnalyzer 通过 TCP 发 base64 PNG → 服务端用 Pillow 解码验证真实像素。"""
    from config.settings import settings
    from infra.data_process.core.image_analyzer import ImageAnalyzer
    import infra.data_process.core.image_analyzer as ia_mod
    from infra.tool_manager.tools.perception_tools import understand_screen

    decoded_dims: Dict[str, Any] = {}

    def handle_vision(body, req):
        # 真实解析客户端发来的 OpenAI image_url base64，并用 Pillow 验证是有效非空真实截屏
        user_msg = body["messages"][-1]
        img_parts = [p for p in user_msg["content"] if isinstance(p, dict) and p.get("type") == "image_url"]
        assert len(img_parts) == 1, "Vision 请求缺少 image_url"
        data_url = img_parts[0]["image_url"]["url"]
        assert data_url.startswith("data:image/")
        raw_bytes = base64.b64decode(data_url.split(",", 1)[1])
        im = Image.open(io.BytesIO(raw_bytes))
        decoded_dims["size"] = im.size
        decoded_dims["format"] = im.format
        decoded_dims["bytes"] = len(raw_bytes)
        return {
            "choices": [{
                "message": {"content": f"真实截屏已接收（{im.size[0]}x{im.size[1]} {im.format}）：当前为开发环境桌面"},
                "finish_reason": "stop",
            }]
        }

    server = LocalLLMServer([handle_vision])
    orig_default = ia_mod._default_analyzer
    try:
        async with server:
            monkeypatch.setattr(settings, "VISION_BACKEND", "api")
            monkeypatch.setattr(settings, "VISION_API_URL", server.base_url)
            monkeypatch.setattr(settings, "VISION_API_KEY", "test-vision-key")
            monkeypatch.setattr(settings, "VISION_API_MODEL", "e2e-vision-model")
            monkeypatch.setattr(settings, "VISION_API_FORMAT", "openai")
            ia_mod._default_analyzer = ImageAnalyzer()
            await ia_mod._default_analyzer.initialize()
            assert ia_mod._default_analyzer.model_type == "openai"

            res = await understand_screen(focus="桌面窗口")
            desc = res.get("understanding", "")

            # 真实截屏像素与尺寸验证（非假字节）
            assert decoded_dims["bytes"] > 2000
            w, h = decoded_dims["size"]
            assert 200 <= w <= 1920 and h >= 100, f"真实截屏尺寸异常: {(w, h)}"
            assert f"{w}x{h}" in desc
            assert len(server.requests) == 1
    finally:
        ia_mod._default_analyzer = orig_default


# ═════════════════════════════════════════════════════════════════════════════
# E2E #4: 中/小模型多模态图片开关与跨层委派（真实 Pillow PNG + 真实 TCP OpenAI/Anthropic 协议校验）
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_e2e_per_tier_multimodal_images_real_tcp_and_delegation(monkeypatch):
    """用真实 Pillow PNG 图像，经真实 Medium/SmallModelClient 与 ModelRunner，在线缆层验证按层开关与跨层降级。"""
    from config.settings import settings
    from infra.model.medium_model_client import MediumModelClient
    from infra.model.small_model_client import SmallModelClient
    from infra.tool_manager.service_registry import get_capability, register_capability
    from modules.thinking.core.model_runner import ModelRunner
    from modules.thinking.identity import ModelIdentity
    from modules.thinking.turn_images import (
        clear_session_turn_images,
        clear_turn_images,
        get_turn_images,
        set_session_turn_images,
        set_turn_images,
    )

    # 生成真实 120x60 蓝色 PNG（非假 base64 字符串）
    im = Image.new("RGB", (120, 60), (20, 100, 220))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    real_data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    orig_cap = get_capability("turn_images")
    register_capability("turn_images", lambda: (get_turn_images, clear_turn_images))

    server = LocalLLMServer([
        lambda body, req: {"choices": [{"message": {"content": "medium_ok"}, "finish_reason": "stop"}]},
        lambda body, req: {"choices": [{"message": {"content": "medium_text_only"}, "finish_reason": "stop"}]},
        lambda body, req: {"choices": [{"message": {"content": "small_ok"}, "finish_reason": "stop"}]},
        lambda body, req: {"choices": [{"message": {"content": "small_fallback_ok"}, "finish_reason": "stop"}]},
    ])

    sid = "sess_e2e_multimodal"
    try:
        async with server:
            # 1) MediumModelClient: MEDIUM_MODEL_ENABLE_IMAGE=True → 线缆真带 PNG，可解码还原像素 (20,100,220)
            monkeypatch.setattr(settings, "MEDIUM_MODEL_ENABLE_IMAGE", True)
            monkeypatch.setattr(settings, "MEDIUM_MODEL_PROVIDER", "")
            mc = MediumModelClient(api_key="k", api_url=server.chat_url, timeout=10, enable_thinking=False)
            set_turn_images([real_data_url])
            r1 = await mc.chat([ChatMessage(role="user", content="检查按钮颜色")])
            assert r1.message.content == "medium_ok"
            wire1_content = server.requests[0]["body"]["messages"][-1]["content"]
            assert isinstance(wire1_content, list)
            img_b64 = wire1_content[1]["image_url"]["url"].split(",", 1)[1]
            decoded = Image.open(io.BytesIO(base64.b64decode(img_b64)))
            assert decoded.size == (120, 60)
            assert decoded.getpixel((60, 30)) == (20, 100, 220)

            # 2) MediumModelClient: MEDIUM_MODEL_ENABLE_IMAGE=False → 线缆纯文本，绝不发图
            monkeypatch.setattr(settings, "MEDIUM_MODEL_ENABLE_IMAGE", False)
            set_turn_images([real_data_url])
            r2 = await mc.chat([ChatMessage(role="user", content="检查按钮颜色")])
            assert r2.message.content == "medium_text_only"
            assert isinstance(server.requests[1]["body"]["messages"][-1]["content"], str)
            await mc.close()

            # 3) 跨层委派：真实 ModelRunner(expert) + 真实 SmallModelClient
            #    3a) direct + SMALL_MODEL_ENABLE_IMAGE=True → 专家真拿到原图并经 TCP 发给小模型
            monkeypatch.setattr(settings, "EXECUTION_MODE", "full")
            monkeypatch.setattr(settings, "CHAT_IMAGE_MODE", "direct")
            monkeypatch.setattr(settings, "SMALL_MODEL_ENABLE_IMAGE", True)
            monkeypatch.setattr(settings, "SMALL_MODEL_PROVIDER", "")
            sc = SmallModelClient(api_key="k", api_url=server.chat_url, timeout=10, enable_thinking=False)
            set_session_turn_images(sid, [real_data_url], description="蓝色矩形按钮(120x60)")

            ident = ModelIdentity(model_id="expert_01", name="视觉专家", tier="expert", role="expert_ui_designer")
            inst = type("Inst", (), {"client": sc, "identity": ident, "model_id": "expert_01"})()
            exp_runner = ModelRunner(model_instance=inst, blackboard=None, session_id=sid)
            out3 = await exp_runner._generate_with_tools("sys", "请识别按钮颜色", sc)
            assert out3 == "small_ok"
            wire3_user = [m for m in server.requests[2]["body"]["messages"] if m["role"] == "user"][-1]
            assert isinstance(wire3_user["content"], list)
            assert wire3_user["content"][1]["type"] == "image_url"

            #    3b) SMALL_MODEL_ENABLE_IMAGE=False → 专家不发原图，改把视觉描述注入 user 消息
            monkeypatch.setattr(settings, "SMALL_MODEL_ENABLE_IMAGE", False)
            exp_runner2 = ModelRunner(model_instance=inst, blackboard=None, session_id=sid)
            out4 = await exp_runner2._generate_with_tools("sys", "请识别按钮颜色", sc)
            assert out4 == "small_fallback_ok"
            wire4_user = [m for m in server.requests[3]["body"]["messages"] if m["role"] == "user"][-1]
            assert isinstance(wire4_user["content"], str)
            assert "蓝色矩形按钮(120x60)" in wire4_user["content"]
            await sc.close()
    finally:
        clear_turn_images()
        clear_session_turn_images(sid)
        if orig_cap is not None:
            register_capability("turn_images", orig_cap)
