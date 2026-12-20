"""桌宠独立存储 — 独立 SQLite（data/pet.db），与主库 memory.db 完全隔离

桌宠不再作为 ChatSession（pet_main）存在，改为独立页面形态，因此配置、
对话历史、记忆全部落在自己的库中：

- pet_config  桌宠配置（单行）：独立人设 / 独立 API 配置 / 循环类型
- pet_history 桌宠对话历史（不再写入 sessions 表的 pet_main 会话）
- pet_memory  桌宠独立记忆条目（不共享全局 event_store）

复用 utils/logger 与 config.settings 的路径约定，但连接与表完全独立。
"""
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.logger import setup_logger

logger = setup_logger("pet_store")


# @link:block FnModulesDesktopPetStoreWlToJson_f4713c = Structure
def _wl_to_json(value) -> str:
    """工具白名单归一为 JSON 字符串（空 list → ''，表示用默认白名单）。"""
    if isinstance(value, str):
        return value  # 已经是 JSON 字符串
    if not value:
        return ""
    return json.dumps([str(x) for x in value], ensure_ascii=False)


# 项目根（独立于 modules.database，避免引入 sqlalchemy 依赖）
PROJECT_ROOT = Path(__file__).resolve().parents[2]  # <project>/modules/desktop_pet/store.py → <project>
PET_DB_PATH = os.environ.get("PET_DB_PATH") or str(PROJECT_ROOT / "data" / "pet.db")

# 桌宠人设默认值（可经 /stream/pet/config 修改）
DEFAULT_PERSONA = (
    "你是桌面上的 AI 桌宠助手，像 Siri 一样用语音和用户交流。"
    "性格友善、可爱、贴心。回答要简短自然（通常一两句话），适合语音朗读。"
    "用中文回答。"
)


class PetStore:
    """桌宠独立 SQLite 存储（单例）"""

    _instance: Optional["PetStore"] = None
    _lock = threading.Lock()

# @link:block FnModulesDesktopPetStoreInit_b6419c = Structure
    def __init__(self, db_path: str = PET_DB_PATH):
        self._db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()
        self._ensure_default()
        try:
            if os.path.exists(self._db_path):
                os.chmod(self._db_path, 0o600)
        except OSError:
            pass
        try:
            from infra.ports import register as _register_port
            _register_port("desktop_pet.store", PetStore)
        except Exception:
            pass

# @link:block FnModulesDesktopPetStoreGetInstance_69b209 = Structure
    @classmethod
    def get_instance(cls) -> "PetStore":
        """端口优先取桌宠数据存储：接管 ``pet_store`` 端口 = 换掉全部调用点。

        内置单例挪进 ``_builtin_instance``，bootstrap 给这条端口的 provider 指的也是
        它 —— 指回本函数就是 端口→本函数→端口 的一调用即递归，那种接线由
        scripts/seam_catalogue.py 在生成目录时判错。
        """
        from infra.tool_manager.service_registry import get_capability

        factory = get_capability("pet_store")
        if factory is not None:
            return factory()
        return cls._builtin_instance()

# @link:block FnModulesDesktopPetStoreBuiltinInstance_8749db = Structure
    @classmethod
    def _builtin_instance(cls) -> "PetStore":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ── 连接 ──

# @link:block FnModulesDesktopPetStoreConnect_0af126 = Structure
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

# @link:block FnModulesDesktopPetStoreInitSchema_4c798a = Structure
    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pet_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    persona TEXT NOT NULL,
                    api_url TEXT NOT NULL DEFAULT '',
                    api_key TEXT NOT NULL DEFAULT '',
                    api_model TEXT NOT NULL DEFAULT '',
                    api_format TEXT NOT NULL DEFAULT '',
                    api_provider TEXT NOT NULL DEFAULT '',
                    loop_type TEXT NOT NULL DEFAULT 'direct',
                    memory_enabled INTEGER NOT NULL DEFAULT 1,
                    min_think_interval REAL NOT NULL DEFAULT 5,
                    tools_enabled INTEGER NOT NULL DEFAULT 1,
                    self_exploration_enabled INTEGER NOT NULL DEFAULT 0,
                    max_history INTEGER NOT NULL DEFAULT 8,
                    max_output_tokens INTEGER NOT NULL DEFAULT 512,
                    max_loop_rounds INTEGER NOT NULL DEFAULT 0,
                    idle_backoff_max REAL NOT NULL DEFAULT 8,
                    voice_enabled INTEGER NOT NULL DEFAULT 0,
                    realtime_voice INTEGER NOT NULL DEFAULT 0,
                    auto_speak INTEGER NOT NULL DEFAULT 0,
                    active_persona_id INTEGER NOT NULL DEFAULT 1,
                    tools_whitelist TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pet_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    persona_id INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pet_personas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    prompt TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pet_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL DEFAULT 'fact',
                    text TEXT NOT NULL,
                    persona_id INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pet_memory_created ON pet_memory(created_at DESC);
                CREATE TABLE IF NOT EXISTS pet_memory_extract (
                    persona_id INTEGER PRIMARY KEY,
                    pending_count INTEGER NOT NULL DEFAULT 0,
                    last_history_id INTEGER NOT NULL DEFAULT 0,
                    last_counted_history_id INTEGER NOT NULL DEFAULT 0,
                    last_extract_time REAL
                );
                """
            )
            self._migrate(conn)
            conn.commit()
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreMigrate_f6e939 = Structure
    def _migrate(self, conn: sqlite3.Connection) -> None:
        """旧库迁移：pet_config 缺新列时补列（不重建表）"""
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(pet_config)")}
        additions = [
            ("min_think_interval", "REAL NOT NULL DEFAULT 5"),
            ("tools_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("self_exploration_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("max_history", "INTEGER NOT NULL DEFAULT 8"),
            ("max_output_tokens", "INTEGER NOT NULL DEFAULT 512"),
            ("max_loop_rounds", "INTEGER NOT NULL DEFAULT 0"),
            ("idle_backoff_max", "REAL NOT NULL DEFAULT 8"),
            ("voice_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("realtime_voice", "INTEGER NOT NULL DEFAULT 0"),
            ("auto_speak", "INTEGER NOT NULL DEFAULT 0"),
            ("active_persona_id", "INTEGER NOT NULL DEFAULT 1"),
            ("tools_whitelist", "TEXT NOT NULL DEFAULT ''"),
        ]
        for name, ddl in additions:
            if name not in cols:
                conn.execute(f"ALTER TABLE pet_config ADD COLUMN {name} {ddl}")

        hcols = {r["name"] for r in conn.execute("PRAGMA table_info(pet_history)")}
        if "persona_id" not in hcols:
            conn.execute("ALTER TABLE pet_history ADD COLUMN persona_id INTEGER NOT NULL DEFAULT 1")
        mcols = {r["name"] for r in conn.execute("PRAGMA table_info(pet_memory)")}
        if "persona_id" not in mcols:
            conn.execute("ALTER TABLE pet_memory ADD COLUMN persona_id INTEGER NOT NULL DEFAULT 1")
        ecols = {r["name"] for r in conn.execute("PRAGMA table_info(pet_memory_extract)")}
        if "last_counted_history_id" not in ecols:
            conn.execute(
                "ALTER TABLE pet_memory_extract ADD COLUMN last_counted_history_id INTEGER NOT NULL DEFAULT 0"
            )
            # 旧库兼容：将旧 last_history_id 同步到去重列，避免重复计旧轮次
            conn.execute(
                "UPDATE pet_memory_extract SET last_counted_history_id = last_history_id "
                "WHERE last_counted_history_id = 0 AND last_history_id > 0"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pet_memory_persona ON pet_memory(persona_id, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pet_history_persona ON pet_history(persona_id, id)"
        )

        # 人设表：旧库首次升级时用当前 persona 建默认人设
        conn.execute(
            """CREATE TABLE IF NOT EXISTS pet_personas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                prompt TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            )"""
        )
        count = conn.execute("SELECT COUNT(*) AS c FROM pet_personas").fetchone()["c"]
        if count == 0:
            row = conn.execute("SELECT persona FROM pet_config WHERE id = 1").fetchone()
            prompt = (row["persona"] if row else "") or DEFAULT_PERSONA
            cur = conn.execute(
                "INSERT INTO pet_personas (name, prompt, created_at) VALUES (?, ?, ?)",
                ("默认人设", prompt, time.time()),
            )
            conn.execute(
                "UPDATE pet_config SET active_persona_id = ? WHERE id = 1",
                (cur.lastrowid,),
            )
        else:
            cfg = conn.execute("SELECT active_persona_id FROM pet_config WHERE id = 1").fetchone()
            pid = int(cfg["active_persona_id"]) if cfg and cfg["active_persona_id"] else 0
            exists = conn.execute("SELECT id FROM pet_personas WHERE id = ?", (pid,)).fetchone()
            if not exists:
                first = conn.execute("SELECT id FROM pet_personas ORDER BY id LIMIT 1").fetchone()
                if first:
                    conn.execute("UPDATE pet_config SET active_persona_id = ? WHERE id = 1", (first["id"],))
        conn.commit()

    # ── 配置（单行） ──

    _DEFAULT_ROW = (
        DEFAULT_PERSONA, "", "", "", "", "", "direct", 1, 5.0, 1, 0, 8, 512, 3, 8.0, 0, 0, 0, 1, "", 0.0,
    )

    _CONFIG_KEYS = [
        "persona", "api_url", "api_key", "api_model", "api_format", "api_provider",
        "loop_type", "memory_enabled", "min_think_interval", "tools_enabled",
        "self_exploration_enabled", "max_history", "max_output_tokens", "max_loop_rounds",
        "idle_backoff_max", "voice_enabled", "realtime_voice", "auto_speak",
        "active_persona_id", "tools_whitelist",
    ]

# @link:block FnModulesDesktopPetStoreGetConfig_597da0 = Structure
    def get_config(self) -> Dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM pet_config WHERE id = 1").fetchone()
        finally:
            conn.close()
        if row is None:
            self._ensure_default()
            return {
                "persona": DEFAULT_PERSONA,
                "api_url": "", "api_key": "", "api_model": "",
                "api_format": "", "api_provider": "",
                "loop_type": "direct", "memory_enabled": True,
                "min_think_interval": 5.0, "tools_enabled": True,
                "self_exploration_enabled": False,
                "max_history": 8, "max_output_tokens": 512, "max_loop_rounds": 0,
                "idle_backoff_max": 8.0, "voice_enabled": False,
                "realtime_voice": False, "auto_speak": False, "active_persona_id": 1,
                "tools_whitelist": self._default_tools_whitelist(),
            }
        out = dict(row)
        # 布尔列统一为 bool（get_config 与 update_config 返回结构一致）
        for key in (
            "memory_enabled", "tools_enabled", "self_exploration_enabled",
            "voice_enabled", "realtime_voice", "auto_speak",
        ):
            if key in out:
                out[key] = bool(out[key])
        # tools_whitelist：JSON 数组 → list；空字符串 = 用默认白名单（兼容旧库）
        raw_wl = out.get("tools_whitelist", "")
        try:
            out["tools_whitelist"] = (
                json.loads(raw_wl) if raw_wl else self._default_tools_whitelist()
            )
        except Exception:
            out["tools_whitelist"] = self._default_tools_whitelist()
        return out

# @link:block FnModulesDesktopPetStoreDefaultToolsWhitelist_b9a362 = Structure
    @staticmethod
    def _default_tools_whitelist() -> list:
        """默认桌宠工具白名单（= 现有 PET_TOOL_WHITELIST 的排序列表）。"""
        try:
            from modules.desktop_pet.react_loop import CustomLoop
            return sorted(CustomLoop.PET_TOOL_WHITELIST)
        except Exception:
            return ["web_search", "web_fetch", "calc", "list_directory", "understand_screen"]

# @link:block FnModulesDesktopPetStoreEnsureDefault_9ef5bd = Structure
    def _ensure_default(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO pet_config (id, persona, api_url, api_key, api_model,"
                " api_format, api_provider, loop_type, memory_enabled, min_think_interval,"
                " tools_enabled, self_exploration_enabled, max_history, max_output_tokens, max_loop_rounds,"
                " idle_backoff_max, voice_enabled, realtime_voice, auto_speak, active_persona_id,"
                " tools_whitelist, updated_at)"
                " VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._DEFAULT_ROW,
            )
            conn.commit()
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreUpdateConfig_84ba85 = Structure
    def update_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """更新配置（仅更新传入字段，单事务原子写入避免并发丢更新），返回合并后的完整配置"""
        allowed = set(self._CONFIG_KEYS)
        updates: Dict[str, Any] = {}
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k in (
                "memory_enabled", "tools_enabled", "self_exploration_enabled",
                "voice_enabled", "realtime_voice", "auto_speak",
            ):
                updates[k] = 1 if v else 0
            elif k == "min_think_interval":
                try:
                    updates[k] = max(0.0, float(v or 0))
                except (TypeError, ValueError):
                    updates[k] = 5.0
            elif k == "idle_backoff_max":
                try:
                    updates[k] = max(1.0, float(v or 1))
                except (TypeError, ValueError):
                    updates[k] = 8.0
            elif k in ("max_history", "max_output_tokens"):
                try:
                    updates[k] = max(1, int(v or 1))
                except (TypeError, ValueError):
                    updates[k] = self._DEFAULT_ROW[self._CONFIG_KEYS.index(k)]
            elif k == "max_loop_rounds":
                try:
                    updates[k] = max(0, int(v or 0))
                except (TypeError, ValueError):
                    updates[k] = 0
            elif k == "active_persona_id":
                try:
                    updates[k] = max(1, int(v or 1))
                except (TypeError, ValueError):
                    updates[k] = 1
            elif k == "tools_whitelist":
                if isinstance(v, list):
                    wl_list = [str(x) for x in v if str(x).strip()]
                elif isinstance(v, str):
                    try:
                        parsed = json.loads(v)
                        wl_list = [str(x) for x in parsed] if isinstance(parsed, list) else []
                    except Exception:
                        wl_list = []
                else:
                    wl_list = []
                updates[k] = _wl_to_json(wl_list)
            else:
                updates[k] = str(v or "")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO pet_config (id, persona, api_url, api_key, api_model,"
                " api_format, api_provider, loop_type, memory_enabled, min_think_interval,"
                " tools_enabled, self_exploration_enabled, max_history, max_output_tokens, max_loop_rounds,"
                " idle_backoff_max, voice_enabled, realtime_voice, auto_speak, active_persona_id,"
                " tools_whitelist, updated_at)"
                " VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._DEFAULT_ROW,
            )
            if updates:
                set_clause = ", ".join(f"{col}=?" for col in updates.keys()) + ", updated_at=?"
                vals = list(updates.values()) + [time.time()]
                conn.execute(f"UPDATE pet_config SET {set_clause} WHERE id=1", vals)
            conn.commit()
        finally:
            conn.close()
        return self.get_config()

    # ── 对话历史 ──

    # ── 人设 ──

# @link:block FnModulesDesktopPetStoreListPersonas_bc066e = Structure
    def list_personas(self) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, name, prompt, created_at FROM pet_personas ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

# @link:block FnModulesDesktopPetStoreGetActivePersonaId_f2bef8 = Structure
    def get_active_persona_id(self) -> int:
        """当前人设 id；配置缺失/指向已删除人设时回退到最早的一个。"""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT active_persona_id FROM pet_config WHERE id = 1"
            ).fetchone()
            pid = int(row["active_persona_id"]) if row and row["active_persona_id"] else 1
            ok = conn.execute("SELECT id FROM pet_personas WHERE id = ?", (pid,)).fetchone()
            if ok:
                return pid
            first = conn.execute("SELECT id FROM pet_personas ORDER BY id LIMIT 1").fetchone()
            return int(first["id"]) if first else pid
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreGetPersona_393da7 = Structure
    def get_persona(self, pid: int) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, name, prompt, created_at FROM pet_personas WHERE id = ?",
                (int(pid),),
            ).fetchone()
        finally:
            conn.close()
        return dict(row) if row else None

# @link:block FnModulesDesktopPetStoreAddPersona_fe024b = Structure
    def add_persona(self, name: str, prompt: str = "") -> Optional[Dict[str, Any]]:
        name = (name or "").strip() or "新人设"
        prompt = (prompt or "").strip() or DEFAULT_PERSONA
        conn = self._connect()
        try:
            dup = conn.execute(
                "SELECT id FROM pet_personas WHERE lower(name) = lower(?)", (name,)
            ).fetchone()
            if dup:
                return None
            cur = conn.execute(
                "INSERT INTO pet_personas (name, prompt, created_at) VALUES (?, ?, ?)",
                (name, prompt, time.time()),
            )
            conn.commit()
            pid = cur.lastrowid
        finally:
            conn.close()
        return self.get_persona(pid) if pid is not None else None

# @link:block FnModulesDesktopPetStoreUpdatePersona_a21768 = Structure
    def update_persona(self, pid: int, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cur = self.get_persona(pid)
        if not cur:
            return None
        name = (patch.get("name") or cur["name"]).strip() or cur["name"]
        prompt = patch.get("prompt")
        prompt = cur["prompt"] if prompt is None else str(prompt)
        conn = self._connect()
        try:
            dup = conn.execute(
                "SELECT id FROM pet_personas WHERE lower(name) = lower(?) AND id != ?",
                (name, int(pid)),
            ).fetchone()
            if dup:
                return None
            conn.execute(
                "UPDATE pet_personas SET name = ?, prompt = ? WHERE id = ?",
                (name, prompt, int(pid)),
            )
            # 当前人设的提示词即时同步到 config.persona（引擎每轮读取）
            cfg = conn.execute("SELECT active_persona_id FROM pet_config WHERE id = 1").fetchone()
            if cfg and int(cfg["active_persona_id"] or 0) == int(pid):
                conn.execute(
                    "UPDATE pet_config SET persona = ?, updated_at = ? WHERE id = 1",
                    (prompt, time.time()),
                )
            conn.commit()
        finally:
            conn.close()
        return self.get_persona(pid)

# @link:block FnModulesDesktopPetStoreSetActivePersona_80d3cb = Structure
    def set_active_persona(self, pid: int) -> Optional[Dict[str, Any]]:
        persona = self.get_persona(pid)
        if not persona:
            return None
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE pet_config SET active_persona_id = ?, persona = ?, updated_at = ? WHERE id = 1",
                (int(pid), persona["prompt"], time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        return persona

# @link:block FnModulesDesktopPetStoreDeletePersona_af5f48 = Structure
    def delete_persona(self, pid: int) -> bool:
        """删除人设及其专属会话；单事务内防并发删空最后一个人设并清理提炼状态。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cnt_row = conn.execute("SELECT COUNT(*) AS c FROM pet_personas").fetchone()
            if not cnt_row or int(cnt_row["c"] or 0) <= 1:
                conn.rollback()
                return False
            row = conn.execute(
                "SELECT id FROM pet_personas WHERE id = ?", (int(pid),)
            ).fetchone()
            if not row:
                conn.rollback()
                return False
            active = conn.execute(
                "SELECT active_persona_id FROM pet_config WHERE id = 1"
            ).fetchone()
            conn.execute("DELETE FROM pet_history WHERE persona_id = ?", (int(pid),))
            conn.execute("DELETE FROM pet_memory WHERE persona_id = ?", (int(pid),))
            conn.execute("DELETE FROM pet_memory_extract WHERE persona_id = ?", (int(pid),))
            conn.execute("DELETE FROM pet_personas WHERE id = ?", (int(pid),))
            if active and int(active["active_persona_id"] or 0) == int(pid):
                nxt = conn.execute("SELECT id, prompt FROM pet_personas ORDER BY id LIMIT 1").fetchone()
                if nxt:
                    conn.execute(
                        "UPDATE pet_config SET active_persona_id = ?, persona = ?, updated_at = ? WHERE id = 1",
                        (nxt["id"], nxt["prompt"], time.time()),
                    )
            conn.commit()
            return True
        finally:
            conn.close()

    # ── 对话历史（按人设隔离） ──

    # ── 记忆提炼计数（按人设累计用户对话轮次，达阈值才提炼） ──

# @link:block FnModulesDesktopPetStoreGetMemoryExtractState_44c4c2 = Structure
    def get_memory_extract_state(self, persona_id: int) -> Dict[str, Any]:
        """读取人设的记忆提炼计数状态（last_history_id 仅表示已提炼水位线）。"""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT pending_count, last_history_id, last_counted_history_id, last_extract_time "
                "FROM pet_memory_extract WHERE persona_id = ?",
                (int(persona_id),),
            ).fetchone()
            if not row:
                return {
                    "pending_count": 0,
                    "last_history_id": 0,
                    "last_counted_history_id": 0,
                    "last_extract_time": None,
                }
            return {
                "pending_count": int(row["pending_count"] or 0),
                "last_history_id": int(row["last_history_id"] or 0),
                "last_counted_history_id": int(row["last_counted_history_id"] or 0),
                "last_extract_time": row["last_extract_time"],
            }
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreBumpMemoryExtractCount_76ac3b = Structure
    def bump_memory_extract_count(self, persona_id: int, history_id: int) -> int:
        """累加人设的待提炼对话轮次；使用独立去重列 last_counted_history_id，不污染已提炼水位线 last_history_id。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT pending_count, last_counted_history_id FROM pet_memory_extract WHERE persona_id = ?",
                (int(persona_id),),
            ).fetchone()
            cur_count = int(row["pending_count"] or 0) if row else 0
            last_counted = int(row["last_counted_history_id"] or 0) if row else 0
            if history_id <= last_counted:
                conn.rollback()
                return cur_count
            cur_count += 1
            conn.execute(
                "INSERT INTO pet_memory_extract (persona_id, pending_count, last_history_id, last_counted_history_id) "
                "VALUES (?, ?, 0, ?) ON CONFLICT(persona_id) DO UPDATE SET "
                "pending_count=excluded.pending_count, "
                "last_counted_history_id=excluded.last_counted_history_id",
                (int(persona_id), cur_count, int(history_id)),
            )
            conn.commit()
            return cur_count
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreResetMemoryExtractCount_b3b5fe = Structure
    def reset_memory_extract_count(self, persona_id: int, last_history_id: int = 0) -> None:
        """提炼完成后推进已提炼水位线，并按水位线后实际剩余 user 轮次重算 pending_count（防并发丢计数）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT last_history_id, last_counted_history_id FROM pet_memory_extract WHERE persona_id = ?",
                (int(persona_id),),
            ).fetchone()
            prev_extracted = int(row["last_history_id"] or 0) if row else 0
            prev_counted = int(row["last_counted_history_id"] or 0) if row else 0
            new_extracted = max(prev_extracted, int(last_history_id))
            new_counted = max(prev_counted, new_extracted)
            rem_row = conn.execute(
                "SELECT COUNT(*) AS c FROM pet_history WHERE persona_id = ? AND role = 'user' AND id > ?",
                (int(persona_id), new_extracted),
            ).fetchone()
            remaining = int(rem_row["c"] or 0) if rem_row else 0
            conn.execute(
                "INSERT INTO pet_memory_extract "
                "(persona_id, pending_count, last_history_id, last_counted_history_id, last_extract_time) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(persona_id) DO UPDATE SET "
                "pending_count=excluded.pending_count, "
                "last_history_id=excluded.last_history_id, "
                "last_counted_history_id=excluded.last_counted_history_id, "
                "last_extract_time=excluded.last_extract_time",
                (int(persona_id), remaining, new_extracted, new_counted, time.time()),
            )
            conn.commit()
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreGetHistoryAfterId_52781e = Structure
    def get_history_after_id(self, persona_id: int, after_id: int,
                             limit: int = 500) -> List[Dict[str, Any]]:
        """读取人设 id 严格大于 after_id 的对话（正序），用于按水位线取未提炼的对话。"""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, role, content FROM pet_history "
                "WHERE persona_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (int(persona_id), int(after_id), max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # @link:block PetHistoryWrite = Write
    def add_history(self, role: str, content: str, persona_id: Optional[int] = None) -> int:
        pid = int(persona_id) if persona_id else self.get_active_persona_id()
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO pet_history (role, content, persona_id, created_at) VALUES (?, ?, ?, ?)",
                (role, content, pid, time.time()),
            )
            conn.commit()
            return int(cur.lastrowid or 0)
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreGetHistory_6006c5 = Structure
    def get_history(self, limit: int = 20, persona_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """某个人设的最近对话（默认当前人设），含 id 供前端逐条删除。

        取最新的 limit 条（ORDER BY id DESC 内层筛选，外层 ASC 还原时间正序）。
        """
        pid = int(persona_id) if persona_id else self.get_active_persona_id()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM ("
                "  SELECT id, role, content FROM pet_history"
                "  WHERE persona_id = ? ORDER BY id DESC LIMIT ?"
                ") ORDER BY id ASC",
                (pid, max(1, int(limit))),
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

# @link:block FnModulesDesktopPetStoreDeleteHistory_8c406f = Structure
    def delete_history(self, mid: int) -> bool:
        """删除一条桌宠对话（按 pet_history.id）；不存在返回 False"""
        conn = self._connect()
        try:
            c = conn.execute("DELETE FROM pet_history WHERE id = ?", (int(mid),))
            conn.commit()
            return c.rowcount > 0
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreClearHistory_69ab1a = Structure
    def clear_history(self, persona_id: Optional[int] = None) -> None:
        """清空指定人设（默认当前人设）的对话历史及对应记忆提炼计数。"""
        pid = int(persona_id) if persona_id else self.get_active_persona_id()
        conn = self._connect()
        try:
            conn.execute("DELETE FROM pet_history WHERE persona_id = ?", (pid,))
            conn.execute("DELETE FROM pet_memory_extract WHERE persona_id = ?", (pid,))
            conn.commit()
        finally:
            conn.close()

    # ── 独立记忆 ──

# @link:block FnModulesDesktopPetStoreAddMemory_af3e08 = Structure
    def add_memory(self, kind: str, text: str, persona_id: Optional[int] = None) -> Dict[str, Any]:
        pid = int(persona_id) if persona_id else self.get_active_persona_id()
        conn = self._connect()
        try:
            c = conn.execute(
                "INSERT INTO pet_memory (kind, text, persona_id, created_at) VALUES (?, ?, ?, ?)",
                (kind or "fact", text, pid, time.time()),
            )
            conn.commit()
            mid = c.lastrowid
        finally:
            conn.close()
        return {"id": mid, "kind": kind or "fact", "text": text, "persona_id": pid}

# @link:block FnModulesDesktopPetStoreListMemory_eb1a12 = Structure
    def list_memory(self, limit: int = 50, persona_id: Optional[int] = None) -> List[Dict[str, Any]]:
        pid = int(persona_id) if persona_id else self.get_active_persona_id()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, kind, text, created_at FROM pet_memory"
                " WHERE persona_id = ? ORDER BY created_at DESC LIMIT ?",
                (pid, max(1, int(limit))),
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

# @link:block FnModulesDesktopPetStoreDeleteMemory_56501e = Structure
    def delete_memory(self, mid: int) -> bool:
        conn = self._connect()
        try:
            c = conn.execute("DELETE FROM pet_memory WHERE id = ?", (int(mid),))
            conn.commit()
            return c.rowcount > 0
        finally:
            conn.close()

# @link:block FnModulesDesktopPetStoreSearchMemory_11d683 = Structure
    def search_memory(self, limit: int = 200, persona_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """某个人设的最近记忆候选池（向量排序由 memory.py 完成）。"""
        pid = int(persona_id) if persona_id else self.get_active_persona_id()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, kind, text, created_at FROM pet_memory"
                " WHERE persona_id = ? ORDER BY created_at DESC LIMIT ?",
                (pid, max(1, int(limit))),
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]


try:
    from infra.ports import register as _register_port
    _register_port("desktop_pet.store", PetStore)
except Exception:
    pass
