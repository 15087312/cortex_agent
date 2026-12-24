"""HTTP API 客户端 — 复用 aiohttp 连接池"""

from typing import Any, Dict, Optional, List

import aiohttp
from utils.logger import setup_logger

logger = setup_logger("tui_api_client")


class APIClient:
    """后端 REST API 客户端"""

# @link:block FnCliTuiServicesApiClientInit_dc80f6 = Structure
    def __init__(self, api_url: str = "http://localhost:8080", api_key: str = ""):
        self.api_url = api_url.rstrip("/")
        self._api_key = api_key
        self._session: Optional[aiohttp.ClientSession] = None

# @link:block FnCliTuiServicesApiClientGetSession_1f8861 = Structure
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            headers = {}
            if self._api_key:
                headers["X-API-Key"] = self._api_key
            self._session = aiohttp.ClientSession(headers=headers, trust_env=True)
        return self._session

# @link:block FnCliTuiServicesApiClientClose_700515 = Structure
    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

# @link:block FnCliTuiServicesApiClientGet_a4aef5 = Structure
    async def _get(self, path: str, timeout: int = 5) -> Optional[Dict[str, Any]]:
        try:
            s = await self._get_session()
            async with s.get(f"{self.api_url}{path}") as resp:
                if resp.status == 200:
                    return await resp.json()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.warning("API GET %s failed: %s", path, e)
        return None

# @link:block FnCliTuiServicesApiClientPost_11e6c5 = Structure
    async def _post(self, path: str, timeout: int = 3, **kwargs) -> Optional[aiohttp.ClientResponse]:
        try:
            s = await self._get_session()
            return await s.post(f"{self.api_url}{path}", **kwargs)
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.warning("API POST %s failed: %s", path, e)
            return None

# @link:block FnCliTuiServicesApiClientPut_f78eeb = Structure
    async def _put(self, path: str, timeout: int = 3, **kwargs) -> Optional[aiohttp.ClientResponse]:
        try:
            s = await self._get_session()
            return await s.put(f"{self.api_url}{path}", **kwargs)
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.warning("API PUT %s failed: %s", path, e)
        return None

# @link:block FnCliTuiServicesApiClientHealth_d25602 = Structure
    async def health(self) -> bool:
        try:
            s = await self._get_session()
            async with s.get(f"{self.api_url}/health") as resp:
                return resp.status == 200
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.debug("Health check failed (degradation): %s", e)
            return False

# @link:block FnCliTuiServicesApiClientGetStatus_5bcff0 = Structure
    async def get_status(self) -> Optional[Dict[str, Any]]:
        result = await self._get("/stream/status")
        return result.get("data", {}) if result else None

# @link:block FnCliTuiServicesApiClientGetMemory_6ff8cc = Structure
    async def get_memory(self) -> Optional[Dict[str, Any]]:
        result = await self._get("/management/memory", timeout=5)
        return result.get("data", {}) if result else None

# @link:block FnCliTuiServicesApiClientGetSessions_94046a = Structure
    async def get_sessions(self) -> Optional[List[Dict[str, Any]]]:
        result = await self._get("/stream/sessions", timeout=5)
        if result and result.get("success") and isinstance(result.get("data"), list):
            return result["data"]
        return None

# @link:block FnCliTuiServicesApiClientGetSessionMessages_0b8402 = Structure
    async def get_session_messages(self, session_id: str, limit: int = 100) -> Optional[List[Dict[str, Any]]]:
        """获取指定会话的历史消息"""
        result = await self._get(f"/stream/sessions/{session_id}/messages?limit={limit}", timeout=5)
        if result and result.get("success"):
            return result.get("data", [])
        return None

    # ── 思考控制 ──

    # @link:block APIClient_Emit = Emit
    async def stop_thinking(self, session_id: str = "") -> bool:
        """停止当前思考处理"""
        try:
            path = "/stream/stop"
            if session_id:
                path += f"?session_id={session_id}"
            resp = await self._post(path, timeout=3)
            return resp is not None and resp.status in [200, 204]
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.warning("stop_thinking request failed: %s", e)
        return False

    # ── 配置管理 ──

# @link:block FnCliTuiServicesApiClientGetConfig_3dfb39 = Structure
    async def get_config(self) -> Optional[Dict[str, Any]]:
        """获取当前应用配置"""
        result = await self._get("/config", timeout=3)
        return result.get("data", {}) if result else None

# @link:block FnCliTuiServicesApiClientUpdateConfig_8bb24b = Structure
    async def update_config(self, key: str, value: Any) -> bool:
        """更新配置项"""
        try:
            resp = await self._put(f"/config/{key}", json={"value": value}, timeout=3)
            return resp is not None and resp.status in [200, 204]
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.warning("update_config(%s) failed: %s", key, e)
        return False
