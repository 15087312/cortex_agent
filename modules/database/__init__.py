# @link:block CovModulesDatabaseInitModule = Structure
"""
数据库模块

提供:
- SQLite 持久化
- diskcache 缓存层
"""
from .connection import DatabaseManager, db_manager, Base, DatabaseConfig
from .disk_cache import DiskCache, disk_cache
from . import agent_instance_repo as _agent_instance_repo  # noqa: F401 — 注册 database.agent_instances 端口

__all__ = [
    "DatabaseManager",
    "db_manager",
    "Base",
    "DatabaseConfig",
    "DiskCache",
    "disk_cache",
]
