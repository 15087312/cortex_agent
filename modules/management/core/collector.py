"""
管理核心 - 模块注册表和状态收集器

提供：
1. 模块注册表 - 自动发现所有模块
2. 状态收集器 - 聚合所有模块状态
3. 健康检查 - 检查各模块运行状态
"""
import time
import os
from pathlib import Path as FilePath
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass, field
from utils.logger import setup_logger

logger = setup_logger("management_core")

PROJECT_ROOT = FilePath(__file__).resolve().parents[3]


@dataclass
class ModuleInfo:
    """模块信息"""
    name: str
    module_path: str
    has_api: bool = False
    has_core: bool = False
    status: str = "discovered"
    last_check: float = 0.0
    info: Dict[str, Any] = field(default_factory=dict)
    capabilities: List[str] = field(default_factory=list)


class ModuleRegistry:
    """模块注册表 - 自动发现所有模块"""
    
# @link:block FnModulesManagementCoreCollectorInit_e1e5f0 = Structure
    def __init__(self):
        self.modules: Dict[str, ModuleInfo] = {}
        self._discover_modules()
    
    # @link:block ModuleScan = Loop(Guard)
# 注：模块登记 self.modules[name]= 是内存 dict 下标写，非持久 Write，故不进项
    def _discover_modules(self) -> None:
        """自动发现所有模块"""
        modules_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        
        module_dirs = [
            "database",
            "info_process",
            "memory",
            "perception",
            "output_system",
            "security_system",
            "thinking",
            "tool_manager"
        ]
        
        for module_name in module_dirs:
            module_path = os.path.join(modules_dir, module_name)
            
            if not os.path.isdir(module_path):
                continue
            
            has_api = os.path.exists(os.path.join(module_path, "api.py"))
            has_core = os.path.exists(os.path.join(module_path, "core"))
            
            self.modules[module_name] = ModuleInfo(
                name=module_name,
                module_path=module_path,
                has_api=has_api,
                has_core=has_core,
                status="discovered",
                last_check=time.time()
            )
        
        logger.info(f"发现 {len(self.modules)} 个模块")
    
# @link:block FnModulesManagementCoreCollectorGetModule_2299e2 = Structure
    def get_module(self, name: str) -> Optional[ModuleInfo]:
        """获取模块信息"""
        return self.modules.get(name)
    
# @link:block FnModulesManagementCoreCollectorGetAllModules_0ce4f0 = Structure
    def get_all_modules(self) -> List[ModuleInfo]:
        """获取所有模块"""
        return list(self.modules.values())
    
class StatusCollector:
    """状态收集器 - 收集所有模块状态"""
    
# @link:block FnModulesManagementCoreCollectorInit_bea8e5 = Structure
    def __init__(self, registry: ModuleRegistry):
        self.registry = registry
        self._collectors: Dict[str, Callable] = {}
        self._register_collectors()
    
# @link:block FnModulesManagementCoreCollectorRegisterCollectors_5604d7 = Structure
    def _register_collectors(self) -> None:
        """注册各模块的收集器"""
        self._collectors["memory"] = self._collect_memory

        self._collectors["thinking"] = self._collect_thinking
        self._collectors["attention"] = self._collect_attention
        self._collectors["info_process"] = self._collect_info_process
        self._collectors["perception"] = self._collect_perception
        self._collectors["security_system"] = self._collect_security
        self._collectors["output_system"] = self._collect_output
        self._collectors["database"] = self._collect_database
        self._collectors["tool_manager"] = self._collect_tool_manager
    
    # @link:block StatusCollect
    def collect_all(self) -> Dict[str, Any]:
        """收集所有模块状态"""
        results = {}
        for module_name in self.registry.modules:
            try:
                collector = self._collectors.get(module_name)
                if collector:
                    results[module_name] = collector()
                else:
                    results[module_name] = self._collect_generic(module_name)
            except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as e:
                logger.error(f"收集 {module_name} 状态失败: {e}")
                results[module_name] = {"status": "error", "error": "Module collection failed"}
        return results
    
# @link:block FnModulesManagementCoreCollectorCollectGeneric_4b8a83 = Structure
    def _collect_generic(self, module_name: str) -> Dict[str, Any]:
        """通用收集器"""
        return {
            "status": "available",
            "has_api": self.registry.modules[module_name].has_api,
            "has_core": self.registry.modules[module_name].has_core
        }
    
# @link:block FnModulesManagementCoreCollectorCollectMemory_f3235a = Structure
    def _collect_memory(self) -> Dict[str, Any]:
        """收集记忆模块状态（真实查询 EventStore 事件数）"""
        try:
            from modules.memory.event_store import EventStore
            store = EventStore.get_instance()
            count = int(store.count_events())
            return {
                "status": "healthy",
                "note": "事件驱动记忆 (EventReducer + EventStore + EventRetrieval)",
                "event_count": count,
            }
        except (sqlite3.Error, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning(f"[_collect_memory] 记忆库状态探测失败: {e}")
            return {"status": "error", "error": "Memory store unavailable", "event_count": 0}
    
# @link:block FnModulesManagementCoreCollectorCollectThinking_742ddb = Structure
    def _collect_thinking(self) -> Dict[str, Any]:
        """收集思维模块状态（真实探测模型工厂就绪态）"""
        try:
            from modules.thinking.model_factory import get_model_factory
            factory = get_model_factory()
            big_ready = factory.get_client("large") is not None
            return {
                "status": "healthy" if big_ready else "degraded",
                "capabilities": [
                    "continuous_thinking",
                    "emotion_judgment",
                    "value_matching",
                    "expert_management"
                ],
                "available": big_ready,
            }
        except Exception as e:
            logger.warning(f"[_collect_thinking] 思维模块探测失败: {e}")
            return {"status": "error", "error": "Resource collection failed"}
    
# @link:block FnModulesManagementCoreCollectorCollectAttention_530568 = Structure
    def _collect_attention(self) -> Dict[str, Any]:
        """收集注意力模块状态"""
        try:
            return {
                "status": "healthy",
                "capabilities": [
                    "weight_calculation",
                    "task_scheduling",
                    "priority_queue"
                ],
                "available": True
            }
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):  # pragma: no cover - 纯字面量 try 体不可能抛异常，防御性兜底
            return {"status": "error", "error": "Resource collection failed"}
    
# @link:block FnModulesManagementCoreCollectorCollectInfoProcess_8feaa9 = Structure
    def _collect_info_process(self) -> Dict[str, Any]:
        """收集信息处理模块状态"""
        try:
            from infra.data_process.core.image_analyzer import ImageAnalyzer
            from infra.data_process.core.speech_recognizer import SpeechRecognizer
            
            analyzer = ImageAnalyzer()
            recognizer = SpeechRecognizer()
            
            return {
                "status": "healthy",
                "image_analyzer": {
                    "type": analyzer.model_type,
                    "initialized": analyzer._initialized
                },
                "speech_recognizer": {
                    "model": recognizer.model_name,
                    "initialized": recognizer._initialized
                }
            }
        except Exception:
            return {"status": "error", "error": "Resource collection failed"}
    
# @link:block FnModulesManagementCoreCollectorCollectPerception_ac8272 = Structure
    def _collect_perception(self) -> Dict[str, Any]:
        """收集感知模块状态"""
        try:
            from modules.management.core.interfaces import get_perception_status_port

            return get_perception_status_port().get_status()
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
            return {"status": "error", "error": "Resource collection failed"}

# @link:block FnModulesManagementCoreCollectorCollectSecurity_a00914 = Structure
    def _collect_security(self) -> Dict[str, Any]:
        """收集安全模块状态"""
        try:
            from modules.management.core.interfaces import get_security_status_port

            return get_security_status_port().get_status()
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
            return {"status": "error", "error": "Resource collection failed"}

# @link:block FnModulesManagementCoreCollectorCollectOutput_fda1af = Structure
    def _collect_output(self) -> Dict[str, Any]:
        """收集输出模块状态（真实探测输入控制器与 TTS 状态）"""
        try:
            from modules.output_system.input_controller import input_controller
            from modules.output_system.tts import TTSEngine
            ctrl_status = input_controller.get_status()
            tts_enabled = TTSEngine().enabled
            is_paused = bool(isinstance(ctrl_status, dict) and ctrl_status.get("paused"))
            return {
                "status": "degraded" if is_paused else "healthy",
                "capabilities": [
                    "archiver",
                    "distributor",
                    "validators"
                ],
                "available": not is_paused,
                "tts_enabled": tts_enabled,
            }
        except Exception as e:
            logger.warning(f"[_collect_output] 输出模块探测失败: {e}")
            return {"status": "error", "error": "Resource collection failed"}
    
# @link:block FnModulesManagementCoreCollectorCollectDatabase_59b484 = Structure
    def _collect_database(self) -> Dict[str, Any]:
        """收集数据库模块状态（使用当前配置的 MEMORY_DB_PATH）"""
        try:
            from modules.database.disk_cache import get_disk_cache
            from config.settings import settings
            import sqlite3
            
            stats = get_disk_cache().get_stats()
            
            db_path = getattr(settings, "MEMORY_DB_PATH", "") or str(PROJECT_ROOT / "data" / "memory.db")
            tables = []
            row_counts = {}
            
            db_ok = True
            conn = None
            try:
                conn = sqlite3.connect(db_path)
                cursor = conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = [row[0] for row in cursor.fetchall()]
                
                for table in tables:
                    try:
                        from infra.sql_utils import quote_sqlite_ident
                        safe_table = quote_sqlite_ident(table, allow_any=True)
                        cursor.execute(f"SELECT COUNT(*) FROM {safe_table}")
                        row_counts[table] = cursor.fetchone()[0]
                    except (sqlite3.Error, ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                        logger.warning(f"统计表 {table} 行数失败: {e}")
            except Exception as e:
                db_ok = False
                # 连不上库却返回 healthy + 空 row_counts，健康面板会撒谎
                logger.warning(f"健康检查数据库连接失败: {e}", exc_info=True)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError as _exc:
                        logger.debug("[_collect_database] 关闭数据库连接失败: %s", _exc)
            
            return {
                "status": "healthy" if db_ok else "error",
                "cache_mode": stats.get("mode", "unknown"),
                "cache_size": stats.get("size", 0),
                "database_path": db_path,
                "tables": tables,
                "row_counts": row_counts
            }
        except Exception:
            return {"status": "error", "error": "Resource collection failed"}
    
# @link:block FnModulesManagementCoreCollectorCollectToolManager_d382cc = Structure
    def _collect_tool_manager(self) -> Dict[str, Any]:
        """收集工具管理器状态（真实探测已注册工具数量）"""
        try:
            from infra.tool_manager.tool_registry import ToolRegistry
            tools = ToolRegistry.get_tools_for_api(["*"])
            count = len(tools)
            return {
                "status": "healthy" if count > 0 else "degraded",
                "available": count > 0,
                "tool_count": count,
            }
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning(f"[_collect_tool_manager] 工具注册表探测失败: {e}")
            return {"status": "error", "error": "Resource collection failed"}



