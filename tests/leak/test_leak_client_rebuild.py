"""模型 client 配置变更重建时的 aiohttp session 关闭测试

类型: 资源回收——配置指纹重建 client 时旧 aiohttp session 被关闭，防泄漏
（§53 配置指纹重建 + config_fingerprint.close_client_session）
"""
import asyncio
from unittest.mock import MagicMock

import pytest

from infra.model.config_fingerprint import close_client_session

pytestmark = pytest.mark.leak


def test_close_client_session_none():
    """client 为 None 不崩（防御）"""
    close_client_session(None)


def test_close_client_session_no_session():
    """client 无 _session 属性不崩（防御）"""
    close_client_session(MagicMock(spec=[]))


def test_close_client_session_already_closed():
    """session 已关闭则不再调用 close（防御）"""
    sess = MagicMock()
    sess.closed = True
    client = MagicMock()
    client._session = sess
    close_client_session(client)
    sess.close.assert_not_called()


def test_close_client_session_no_loop():
    """无运行中事件循环：同步关闭 _connector 并清空 _session（避免未 await 协程告警）"""
    sess = MagicMock()
    sess.closed = False
    sess._connector = MagicMock()
    sess._connector.closed = False
    client = MagicMock()
    client._session = sess
    close_client_session(client)
    assert client._session is None
    sess._connector._close.assert_called_once()


def test_close_client_session_with_loop():
    """有运行中事件循环：loop.create_task 调度 close 执行"""
    from unittest.mock import AsyncMock
    sess = MagicMock()
    sess.closed = False
    sess.close = AsyncMock()
    client = MagicMock()
    client._session = sess
    loop = asyncio.new_event_loop()
    try:
        async def _run():
            close_client_session(client)
            await asyncio.sleep(0)  # flush create_task 任务
        loop.run_until_complete(_run())
        assert client._session is None
        sess.close.assert_awaited_once()
    finally:
        loop.close()


def test_close_client_session_close_raises():
    """close 抛异常被吞，不向外传播（防御）"""
    sess = MagicMock()
    sess.closed = False
    sess.close.side_effect = RuntimeError("close 失败")
    client = MagicMock()
    client._session = sess
    close_client_session(client)  # 不崩
