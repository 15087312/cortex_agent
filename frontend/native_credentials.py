"""Native password prompt. JS receives only a completion flag."""
import http.client
import json
from urllib.parse import urlencode

from infra.local_session import proxy_secret
from utils.port_discovery import read_backend_port

LABELS = {
    "large": "主模型", "medium": "中模型", "small": "小模型", "memory": "记忆模型",
    "mental": "心智模型", "vision": "视觉模型", "asr": "语音识别", "tts": "语音合成", "pet": "桌宠",
}


def _post(path, origin, token="", ticket="", payload=None):
    headers = {"Origin": origin, "X-Cortex-Bridge": proxy_secret(), "X-API-Key": token,
               "X-Cortex-Ticket": ticket, "X-Cortex-Native": "1",
               "Content-Type": "application/x-www-form-urlencoded"}
    body = urlencode({"payload": json.dumps(payload)}) if payload else ""
    connection = http.client.HTTPConnection("127.0.0.1", read_backend_port(), timeout=15)
    try:
        connection.request("POST", path, body, headers)
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("无法保存凭据")
        return json.loads(response.read())
    finally:
        connection.close()


def enter_credential(origin, spec):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

    try:
        tier, url = spec["tier"], spec["url"].strip()
        if tier not in LABELS or len(url) > 512 or any(ord(c) < 32 or c in "<>" for c in url):
            return False
        token = _post("/config/client-session", origin)["data"]["session_token"]
        _post("/setup/sensitive/ticket?entry=1", origin, token)
        dialog = QInputDialog()
        dialog.setWindowTitle("Cortex · 保存到系统凭据库")
        dialog.setLabelText(f"{LABELS[tier]} API Key（本次只保存此密钥和服务地址）\n{url or '使用默认服务地址'}")
        dialog.setTextEchoMode(QLineEdit.EchoMode.Password)
        dialog.setOkButtonText("确认保存")
        dialog.setCancelButtonText("取消")
        QTimer.singleShot(55000, dialog.reject)
        if not dialog.exec():
            return False
        value = dialog.textValue().strip()
        dialog.setTextValue("")
        if not value:
            return False
        data = {"api_key": {"set": value}, "api_url": url}
        payload = {"pet": data} if tier == "pet" else {"models": {tier: data}}
        ticket = _post("/setup/sensitive/ticket", origin, token)["ticket"]
        return bool(_post("/setup/sensitive/apply", origin, token, ticket, payload)["success"])
    except Exception:
        QMessageBox.warning(None, "Cortex", "密钥未保存。请检查本机服务、服务地址和系统凭据库权限。")
        return False
