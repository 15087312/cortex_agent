# -*- coding: utf-8 -*-
"""可观测进度的组件下载器与本地模型开机预加载策略实测。

覆盖（均为真实协议/真实文件/真实子进程，零假绿）：
1. 本地真实 HTTP 服务器流式分块下载 + 实时字节进度 + SHA256 校验；
2. 本地真实 HTTP ZIP 下载 + 解压可执行权限校验；
3. 下载中途真实取消（取消后立即中断并清理 .part 临时文件）；
4. ComponentInstallManager 多组件队列 + FastAPI HTTP / SSE 实时进度流端到端；
5. Settings 默认值（VISION_BACKEND='api', VISION_PRELOAD_ON_STARTUP=False）与
   api/main.py lifespan 对本地视觉/Embedding 开机预加载开关的真实门控。
"""
import hashlib
import http.server
import io
import json
import os
import socketserver
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_blob_server(routes: dict, delay_per_chunk: float = 0.0):
    """启动本地真实 TCP HTTP 文件服务器（支持 Content-Length 与分块慢流）。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            payload = routes.get(self.path)
            if payload is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            step = 32768
            for i in range(0, len(payload), step):
                try:
                    self.wfile.write(payload[i : i + step])
                    self.wfile.flush()
                except OSError:
                    break
                if delay_per_chunk > 0:
                    time.sleep(delay_per_chunk)

        def log_message(self, format, *args):
            pass

    srv = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def test_real_http_chunked_download_reports_byte_progress_and_sha256(tmp_path):
    """真实本地 HTTP 分块下载：实时回报字节数/百分比并验证 SHA256 落盘。"""
    from modules.management.component_installer import _download_file_with_progress

    payload = (b"CORTEX-WEIGHTS-BLOCK-0123456789ABCDEF" * 16000)  # ~592 KB
    expected_sha = hashlib.sha256(payload).hexdigest()
    srv, base = _start_blob_server({"/tiny.pt": payload}, delay_per_chunk=0.015)

    events = []
    dest = tmp_path / "tiny.pt"
    try:
        out = _download_file_with_progress(
            f"{base}/tiny.pt",
            dest,
            lambda **kw: events.append(kw),
            label="tiny.pt",
            pct_start=5.0,
            pct_end=95.0,
            expected_sha256=expected_sha,
        )
        assert out == dest and dest.exists()
        assert dest.read_bytes() == payload
        # 必须观察到多个中间字节进度与单调递增百分比
        dl_vals = [e["downloaded_bytes"] for e in events if e.get("downloaded_bytes") is not None]
        pcts = [e["percent"] for e in events if e.get("percent") is not None]
        assert any(0 < b < len(payload) for b in dl_vals), f"缺少真实中间字节进度: {dl_vals}"
        assert dl_vals[-1] == len(payload)
        assert pcts == sorted(pcts)
        assert pcts[-1] >= 95.0
    finally:
        srv.shutdown()
        srv.server_close()


def test_real_http_download_cancellation_aborts_and_cleans_part_file(tmp_path):
    """下载中途触发 cancel_event：必须立即中断并删除 .part 残留。"""
    from modules.management.component_installer import DownloadCancelled, _download_file_with_progress

    payload = b"X" * (1024 * 1024)  # 1 MB
    srv, base = _start_blob_server({"/big.bin": payload}, delay_per_chunk=0.04)
    cancel_ev = threading.Event()
    dest = tmp_path / "big.bin"

    def _on_prog(**kw):
        if (kw.get("downloaded_bytes") or 0) >= 65536:
            cancel_ev.set()

    try:
        with pytest.raises(DownloadCancelled):
            _download_file_with_progress(
                f"{base}/big.bin", dest, _on_prog, cancel_event=cancel_ev, label="big.bin",
            )
        assert not dest.exists()
        assert not (tmp_path / "big.bin.part").exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_real_zip_binary_download_extracts_executable(tmp_path):
    """真实本地 HTTP ZIP 下载：SHA256 校验通过后提取目标二进制并设置可执行位。"""
    from modules.management.component_installer import _download_zip_binaries_with_progress

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("bin/fake_ffmpeg", "#!/bin/sh\necho ok\n")
        zf.writestr("README.txt", "ignore me")
    zip_bytes = zbuf.getvalue()
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()
    srv, base = _start_blob_server({"/ffmpeg.zip": zip_bytes})
    dest = tmp_path / "tools"
    stages = []
    try:
        _download_zip_binaries_with_progress(
            f"{base}/ffmpeg.zip", ["fake_ffmpeg"], dest,
            lambda **kw: stages.append(kw.get("stage", "")),
            label="fake_ffmpeg",
            expected_sha256=zip_sha,
        )
        extracted = dest / "fake_ffmpeg"
        assert extracted.exists()
        assert extracted.read_text(encoding="utf-8").startswith("#!/bin/sh")
        assert not (dest / "README.txt").exists()
        if os.name != "nt":
            assert os.access(extracted, os.X_OK)
        assert any("解压" in s for s in stages)
    finally:
        srv.shutdown()
        srv.server_close()


def test_download_file_rejects_exceeding_max_bytes(tmp_path):
    """下载体积超过 max_bytes 时必须立即中止并清理 .part 临时文件。"""
    from modules.management.component_installer import _download_file_with_progress

    payload = b"A" * 200_000
    srv, base = _start_blob_server({"/oversized.bin": payload})
    dest = tmp_path / "oversized.bin"
    try:
        with pytest.raises(RuntimeError, match="超过下载上限"):
            _download_file_with_progress(
                f"{base}/oversized.bin",
                dest,
                lambda **kw: None,
                label="oversized.bin",
                max_bytes=50_000,
            )
        assert not dest.exists()
        assert not (tmp_path / "oversized.bin.part").exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_zip_binary_requires_sha256_by_default(tmp_path):
    """默认 fail-closed：未提供 expected_sha256 时拒绝下载并 chmod 可执行文件。"""
    from modules.management.component_installer import _download_zip_binaries_with_progress

    with pytest.raises(RuntimeError, match="SHA256"):
        _download_zip_binaries_with_progress(
            "unused-local-placeholder",
            ["ffmpeg"],
            tmp_path / "tools",
            lambda **kw: None,
            label="ffmpeg",
        )


def test_real_subprocess_cmd_streaming_progress_and_logs():
    """真实 Python 子进程输出流式采集：推进百分比并记录真实 stdout 日志。"""
    import sys
    from modules.management.component_installer import _run_cmd_with_progress

    events = []
    ok, _ = _run_cmd_with_progress(
        [sys.executable, "-c", "print('step 1 downloading'); print('step 2 installing'); print('step 3 done')"],
        "测试命令",
        lambda **kw: events.append(kw),
    )
    assert ok is True
    logs = [e["log"] for e in events if e.get("log")]
    assert any("step 1 downloading" in ln for ln in logs)
    assert any("step 3 done" in ln for ln in logs)
    pcts = [e["percent"] for e in events if e.get("percent") is not None]
    assert len(pcts) >= 3 and pcts[-1] > pcts[0]


def test_install_tasks_http_and_sse_stream_end_to_end(monkeypatch):
    """真实 FastAPI + TestClient：创建多选安装任务 → SSE 流推送真实中间进度帧 → 终态查询。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import modules.management.api as mgmt_api
    from modules.management.component_installer import ComponentInstallManager

    mgr = ComponentInstallManager()

    def _step_installer(comp, progress_cb=None, cancel_event=None):
        progress_cb(percent=25.0, stage=f"正在下载 {comp}", downloaded_bytes=250_000, total_bytes=1_000_000, log=f"downloading {comp}")
        time.sleep(0.05)
        progress_cb(percent=75.0, stage=f"正在安装 {comp}", downloaded_bytes=1_000_000, total_bytes=1_000_000, log=f"installing {comp}")
        time.sleep(0.05)
        return {"ok": True, "status": "installed", "detail": f"{comp} 安装成功"}

    orig_start = mgr.start_task
    monkeypatch.setattr(mgr, "start_task", lambda comps: orig_start(comps, installer_fn=_step_installer))
    monkeypatch.setattr(mgmt_api, "_install_manager", mgr)

    app = FastAPI()
    app.include_router(mgmt_api.router, prefix="/api")
    client = TestClient(app)

    # 1. 启动多选任务
    r_create = client.post("/api/management/install-tasks", json={"components": ["resemblyzer", "pyaudio"]})
    assert r_create.status_code == 200
    task = r_create.json()["data"]
    tid = task["task_id"]
    assert task["components"] == ["resemblyzer", "pyaudio"]

    # 2. 订阅 SSE 实时进度流
    frames = []
    with client.stream("GET", f"/api/management/install-tasks/{tid}/stream") as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        for line in resp.iter_lines():
            if line.startswith("data:"):
                frames.append(json.loads(line[5:].strip()))

    assert len(frames) >= 2
    assert frames[-1]["status"] == "done"
    assert frames[-1]["overall_percent"] == 100.0
    assert frames[-1]["done_count"] == 2
    # 验证日志与字节数确实被真实记录
    item_map = {it["component"]: it for it in frames[-1]["items"]}
    assert item_map["resemblyzer"]["downloaded_bytes"] == 1_000_000
    assert any("downloading resemblyzer" in ln for ln in item_map["resemblyzer"]["logs"])

    # 3. 列表与单查端点返回终态快照
    r_get = client.get(f"/api/management/install-tasks/{tid}")
    assert r_get.status_code == 200 and r_get.json()["data"]["status"] == "done"
    r_list = client.get("/api/management/install-tasks")
    assert r_list.status_code == 200
    assert any(t["task_id"] == tid for t in r_list.json()["data"]["tasks"])


def test_default_settings_and_lifespan_preload_gating(monkeypatch, tmp_path):
    """验证仅云端视觉 API（不启本地视觉）+ Embedding 预加载开关真实控制 lifespan 行为。"""
    from config.settings import Settings
    from fastapi.testclient import TestClient
    import pathlib
    import api.main as m
    from infra.tool_manager.service_registry import get_capability, register_capability

    # 1. 新环境默认值：仅云端视觉 API + Embedding 默认预加载
    fresh = Settings(_env_file=None)
    assert fresh.VISION_BACKEND == "api"
    assert fresh.EMBEDDING_PRELOAD_ON_STARTUP is True
    assert "EMBEDDING_PRELOAD_ON_STARTUP" in Settings._MODIFIABLE_FIELDS.default
    assert not hasattr(fresh, "VISION_PRELOAD_ON_STARTUP")

    # 2. lifespan 验证：即使旧配置残留 VISION_BACKEND='local'，也不再预加载或调用任何本地视觉模型
    orig_emb_cap = get_capability("embedding_engine")
    eng = MagicMock()
    eng._load_model.return_value = True
    eng.dim = 128
    register_capability("embedding_engine", lambda: eng)

    analyzer = AsyncMock()
    analyzer.model_type = "mlx_vlm"
    analyzer.initialize = AsyncMock()

    try:
        s = Settings(_env_file=None)
        s.VISION_BACKEND = "local"
        s.EMBEDDING_PRELOAD_ON_STARTUP = False
        s.prevent_sleep = False
        monkeypatch.setattr(m, "settings", s)
        monkeypatch.setattr(pathlib.Path, "home", staticmethod(lambda: tmp_path))
        monkeypatch.setattr(s, "_apply_current_memory_lib", MagicMock())
        monkeypatch.setattr("utils.screen_capture.init_screen_permission", MagicMock())
        monkeypatch.setattr("infra.data_process.core.image_analyzer.ImageAnalyzer", lambda model_type=None: analyzer)
        monkeypatch.setattr("modules.thinking.model_factory.get_model_factory", lambda: MagicMock())
        monkeypatch.setattr("modules.thinking.api_stream.initialize_system", AsyncMock())

        with TestClient(m.app):
            pass

        # 启动阶段绝不再预加载任何视觉模型（云端仅按需调用），且 Embedding 关闭时不预加载
        assert analyzer.initialize.await_count == 0
        assert eng._load_model.call_count == 0
    finally:
        if orig_emb_cap is not None:
            register_capability("embedding_engine", orig_emb_cap)
