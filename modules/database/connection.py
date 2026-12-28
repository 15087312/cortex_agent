"""
数据库连接管理
只使用 SQLite（零配置、可打包）
"""
import os
from pathlib import Path
from contextlib import contextmanager
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker, Session, declarative_base
from sqlalchemy.pool import NullPool
from utils.logger import setup_logger
from typing import Any

logger = setup_logger("database")

Base: Any = declarative_base()

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class DatabaseConfig:
    """数据库配置"""
    
# @link:block FnModulesDatabaseConnectionInit_f3ceaf = Structure
    def __init__(self):
        self.sqlite_path = os.environ.get("SQLITE_PATH")
        if not self.sqlite_path:
            self.sqlite_path = str(PROJECT_ROOT / "data" / "memory.db")
    
# @link:block FnModulesDatabaseConnectionGetUrl_87aa33 = Structure
    def get_url(self) -> str:
        """获取数据库 URL"""
        db_dir = os.path.dirname(self.sqlite_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        else:
            os.makedirs(PROJECT_ROOT / "data", exist_ok=True)
        return f"sqlite:///{self.sqlite_path}"


config = DatabaseConfig()


class DatabaseManager:
    """数据库管理器"""

# @link:block FnModulesDatabaseConnectionInit_083d11 = Structure
    def __init__(self) -> None:
        self._engine = None
        self._session_factory: Any = None
        self._tables_created = False
        self._lock = _threading.RLock()

    # @link:block DbInit = Guard · Write
    def initialize(self):
        """初始化数据库"""
        if self._engine is not None:
            return
        with self._lock:
            if self._engine is not None:
                return

            url = config.get_url()

            self._engine = create_engine(
                url,
                connect_args={"check_same_thread": False, "timeout": 30},
                poolclass=NullPool,
                echo=False
            )

            # 启用 WAL 模式：支持并发读写，不锁库
# @link:block FnModulesDatabaseConnectionSetSqlitePragma_71e73b = Structure
            @event.listens_for(self._engine, "connect")
            def set_sqlite_pragma(dbapi_conn, connection_record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.close()

            logger.debug(f"SQLite 数据库初始化 (WAL模式): {config.sqlite_path}")

            self._session_factory = sessionmaker(
                bind=self._engine,
                autocommit=False,
                autoflush=False
            )

            self.create_tables()
    
# @link:block FnModulesDatabaseConnectionCreateTables_6c823d = Structure
    def create_tables(self):
        """创建表（幂等：重复调用自动跳过）"""
        if self._tables_created:
            return
        # 确保 Risk 公共 ORM 模型在 create_all 前已注册到 Base.metadata
        from modules.database import risk_models  # noqa: F401
        Base.metadata.create_all(self._engine)
        self._migrate()
        self._tables_created = True
        logger.info("数据库表创建完成")

# @link:block FnModulesDatabaseConnectionMigrate_b96126 = Structure
    def _migrate(self):
        """增量迁移：为已有数据库添加新列和索引"""
        migrations = [
            ("short_term_memories", "session_id", "VARCHAR(100) DEFAULT ''"),
            ("agent_instances", "role_id", "VARCHAR(100) DEFAULT ''"),
            ("agent_instances", "created_by_role", "VARCHAR(100) DEFAULT ''"),
            ("agent_instances", "model_name", "VARCHAR(120) DEFAULT ''"),
            ("agent_instances", "persistence_scope", "VARCHAR(20) DEFAULT 'persistent'"),
            ("agent_instances", "last_session_id", "VARCHAR(100) DEFAULT ''"),
            ("agent_messages", "thread_id", "VARCHAR(160) DEFAULT ''"),
            ("agent_messages", "task_id", "VARCHAR(120) DEFAULT ''"),
            ("agent_messages", "sender_role", "VARCHAR(100) DEFAULT ''"),
            ("agent_messages", "recipient_role", "VARCHAR(100) DEFAULT ''"),
            ("agent_messages", "model_name", "VARCHAR(120) DEFAULT ''"),
            ("memory_extract_state", "last_message_created_at", "DATETIME"),
        ]
        for table, column, col_def in migrations:
            try:
                with self._engine.connect() as conn:
                    conn.execute(
                        text(
                            f"ALTER TABLE {table} ADD COLUMN {column} {col_def}"
                        )
                    )
                    conn.commit()
                    logger.info(f"迁移: {table}.{column} 已添加")
            except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
                msg = str(e)
                # 新库还没有这张表、或重复执行已加过列，都是良性；其它失败会让查询缺列
                if "no such table" in msg or "duplicate column" in msg or "already exists" in msg:
                    logger.debug(f"[DB迁移] {table}.{column} 跳过 (表不存在或列已存在)")
                else:
                    logger.warning(f"[DB迁移] {table}.{column} 添加失败: {e}", exc_info=True)

        # 添加查询索引
        index_migrations = [
            "CREATE INDEX IF NOT EXISTS idx_stm_memory_type ON short_term_memories(memory_type)",
            "CREATE INDEX IF NOT EXISTS idx_stm_owner ON short_term_memories(owner)",
            "CREATE INDEX IF NOT EXISTS idx_stm_session_id ON short_term_memories(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_stm_created_at ON short_term_memories(created_at)",
            "CREATE INDEX IF NOT EXISTS idx_stm_is_active ON short_term_memories(is_active)",
            "CREATE INDEX IF NOT EXISTS ix_agent_instances_role_id ON agent_instances(role_id)",
            "CREATE INDEX IF NOT EXISTS ix_agent_instances_creator_role ON agent_instances(created_by_role, persistence_scope)",
            "CREATE INDEX IF NOT EXISTS ix_agent_messages_thread_time ON agent_messages(thread_id, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_agent_messages_task_id ON agent_messages(task_id)",
        ]
        for sql in index_migrations:
            try:
                with self._engine.connect() as conn:
                    conn.execute(text(sql))
                    conn.commit()
            except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
                if "no such table" in str(e):
                    logger.debug(f"[DB迁移] 索引跳过 (表不存在): {sql}")
                else:
                    logger.warning(f"[DB迁移] 索引创建失败: {sql}: {e}", exc_info=True)
    
    # @link:block DbConn
    @contextmanager
    def get_session(self) -> Session:
        """获取数据库会话"""
        if self._session_factory is None:
            self.initialize()

        session = self._session_factory()  # type: ignore[misc]  # initialize() 已确保非 None
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    
# @link:block FnModulesDatabaseConnectionGetSessionWithoutCommit_56b0de = Structure
    def get_session_without_commit(self) -> Session:
        """获取数据库会话（不自动提交）"""
        if self._session_factory is None:
            self.initialize()
        return self._session_factory()  # type: ignore[misc]  # initialize() 已确保非 None
    
# @link:block FnModulesDatabaseConnectionClose_610cef = Structure
    def close(self):
        """关闭数据库"""
        with self._lock:
            if self._engine:
                self._engine.dispose()
                self._engine = None
                self._session_factory = None
                self._tables_created = False
                logger.info("数据库连接已关闭")


import threading as _threading

_db_manager = None
_db_manager_lock = _threading.Lock()


# @link:block FnModulesDatabaseConnectionGetDbManager_b36c79 = Structure
def get_db_manager() -> DatabaseManager:
    """端口优先取数据库管理器：接管 ``db_manager`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_db_manager`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("db_manager")
    if factory is None:
        return _default_db_manager()
    return factory()


# @link:block FnModulesDatabaseConnectionDefaultDbManager_0e49d2 = Structure
def _default_db_manager() -> DatabaseManager:
    """获取数据库管理器单例"""
    global _db_manager
    if _db_manager is None:
        with _db_manager_lock:
            if _db_manager is None:
                _db_manager = DatabaseManager()
    return _db_manager


# 向后兼容：这个名字在 import 期就把实现定死了（谁 `from ... import db_manager`
# 谁就绕过端口，接管换不掉它）。新代码一律用 get_db_manager()。
db_manager = get_db_manager()
