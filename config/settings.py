# @link:block
"""
全局配置类 - 加载.env、管理所有模块的配置
"""
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator
from typing import Callable, List, Optional, TypeVar

from infra.tool_output import MAX_TOOL_RESULT_CHARS

_T = TypeVar("_T")
import os
import sys
import logging

# macOS 双 libomp 兜底：
# faiss 与 torch 各捆绑一份 libomp.dylib，同一进程两套 OpenMP 会 abort（OMP: Error #15）。
# 根因修复是 scripts/fix_macos_libomp.py 将 faiss 的 libomp 依赖指向 torch 的绝对路径
# （dyld 按规范化路径去重 → 单一 OpenMP 运行时）。此变量仅作兜底：
# 若环境未跑过该脚本（升级 faiss/torch 后），KMP 容忍双份不 abort（但不保证稳定）。
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# 记忆库切换互斥锁（模块级，避免作为类属性参与 pydantic pickle）
_MEMORY_SWITCH_LOCK = __import__("threading").RLock()

# personas.yaml / settings.json 写入互斥锁（防止并发 read-modify-write 丢更新）
_PERSONAS_YAML_LOCK = __import__("threading").Lock()
_SETTINGS_JSON_LOCK = __import__("threading").Lock()

logger = logging.getLogger("settings")


class Settings(BaseSettings):
    """全局配置类"""

    # 运行时可通过 API 修改的配置项（api/main.py 的 /config/{key} 端点使用）
    _MODIFIABLE_FIELDS: set = {
        "LOG_LEVEL", "DEBUG", "MAX_WORKERS", "LOGGING_ENABLED",
                "CAUSAL_MAX_ANCHORS", "CAUSAL_MAX_NEIGHBORS_PER_HOP",
        "CAUSAL_MAX_TREE_DEPTH", "CAUSAL_MAX_EVENTS_RECALL", "CAUSAL_MIN_CONFIDENCE",
        "CAUSAL_MIN_COOCCUR", "CAUSAL_HOT_CACHE_TTL",
        "CAUSAL_CONFIDENCE_BOOST_DELTA", "CAUSAL_CONFIDENCE_MAX",
        "EXECUTION_MODE",
        "WORKSPACE_DIR", # 工作区目录（空字符串 = 不限制；非空 = 限制文件/命令操作在该目录内）
        "CORTEX_MODE",   # 对话模式: agent(智能体) / chatonly(纯对话) / risk(多轮讨论)
        "USER_NAME",     # 用户称呼（大模型如何称呼用户）
        "USER_LANGUAGE", # 用户界面语言（AI 回复语言跟随此设置）

        # ── 主模型配置（大/中/小三层，持久化到 ~/.cortex/settings.json）──
        "LARGE_MODEL_API_KEY", "LARGE_MODEL_API_URL", "LARGE_MODEL_NAME", "LARGE_MODEL_API_FORMAT",
        "LARGE_MODEL_PROVIDER", "LARGE_MODEL_CONTEXT_LENGTH", "LARGE_MODEL_MAX_TOKENS",
        "LARGE_MODEL_OPENROUTER_SUPPLIER",
        "LARGE_MODEL_ENABLE_THINKING", "LARGE_MODEL_ENABLE_IMAGE",
        "MEDIUM_MODEL_API_KEY", "MEDIUM_MODEL_API_URL", "MEDIUM_MODEL_NAME",
        "MEDIUM_MODEL_PROVIDER", "MEDIUM_MODEL_CONTEXT_LENGTH", "MEDIUM_MODEL_MAX_TOKENS",
        "MEDIUM_MODEL_OPENROUTER_SUPPLIER",
        "MEDIUM_MODEL_ENABLE_THINKING", "MEDIUM_MODEL_ENABLE_IMAGE",
        "SMALL_MODEL_API_KEY", "SMALL_MODEL_API_URL", "SMALL_MODEL_NAME",
        "SMALL_MODEL_PROVIDER", "SMALL_MODEL_CONTEXT_LENGTH", "SMALL_MODEL_MAX_TOKENS",
        "SMALL_MODEL_OPENROUTER_SUPPLIER",
        "SMALL_MODEL_ENABLE_THINKING", "SMALL_MODEL_ENABLE_IMAGE",
        "PERSONA_PROMPTS",# 自定义人设提示词（JSON: {role: prompt}）
        "SYSTEM_PROMPT_OVERRIDES",  # 完整系统提示词覆盖（JSON: {role: prompt}，高级设置）
        "OUTPUT_TTS_ENABLED",    # TTS 语音输出总开关
        "PET_TTS_ENGINE",        # 桌宠本地 TTS 引擎: auto / qwen3 / kokoro / piper / say
        "PET_TTS_QWEN_MODEL",    # Qwen3-TTS MLX 模型 ID
        "PET_TTS_QWEN_SPEAKER",  # Qwen3-TTS 音色（如 Vivian / Serena / Uncle_Fu）
        "PET_TTS_QWEN_INSTRUCT", # Qwen3-TTS 语气风格指令（可选）
        "PET_TTS_VOICE",         # 桌宠 Kokoro 音色: female=晓艺 / male=云析 / 直接写 voice id
        "CHAT_CONTEXT_MAX_MESSAGES", # 会话上下文最大消息条数
        "CHAT_CONTEXT_MAX_TOKENS",   # 会话上下文最大 Token 数
        "CHAT_SUMMARY_TRIGGER_TOKENS", # 触发自动总结的上下文 Token 阈值
        "CONTEXT_WINDOW_SIZE",   # 大模型上下文窗口大小（token 数，历史裁剪预算基准）
        "CONTEXT_COMPRESS_RATIO", # 上下文裁剪口径=窗口比例时，占用达到窗口的该比例才裁剪
        "CONTEXT_LIMIT_MODE",     # 上下文裁剪口径: ratio(窗口比例) / messages(条数) / tokens(token 数)

        # ── 思考/认知模块开关 ──
        "SPATIAL_ENHANCEMENT_ENABLED",
        "MENTAL_ACTIVITY_ENABLED",   # 心理活动开关（良知内心独白）
        "MENTAL_MODEL_API_KEY", "MENTAL_MODEL_API_URL", "MENTAL_MODEL_NAME",
        "MENTAL_MODEL_API_FORMAT", "MENTAL_MODEL_PROVIDER",
        "MENTAL_MODEL_OPENROUTER_SUPPLIER", "MENTAL_MODEL_MAX_TOKENS",
        "MENTAL_MODEL_TEMPERATURE", "MENTAL_MODEL_TIMEOUT",
        "MEMORY_SUMMARY_ENABLED",    # 记忆提炼总开关（达 MEMORY_EXTRACT_THRESHOLD 后由 EventReducer 提炼）
        "MEMORY_EXTRACT_THRESHOLD",  # 记忆提炼：每 owner 累计多少条消息才总结一次（前端可配置）
        "MEMORY_MODEL_API_KEY", "MEMORY_MODEL_API_URL", "MEMORY_MODEL_NAME",
        "MEMORY_MODEL_API_FORMAT", "MEMORY_MODEL_PROVIDER",
        "MEMORY_MODEL_OPENROUTER_SUPPLIER", "MEMORY_MODEL_MAX_TOKENS", "MEMORY_MODEL_TIMEOUT",
        "SKILLS_ENABLED",            # 技能系统总开关（关闭后模型不加载/不激活任何技能）

        # ── 搜索配置 ──
        "SEARCH_ENGINE_PRIORITY",    # 搜索引擎优先级（逗号分隔）
        "SEARXNG_URL",               # 自部署 searXNG 实例地址

        # ── CortexFlow 工作流引擎 ──
        "CORTEXFLOW_URL",            # 工作流服务地址
        "CORTEXFLOW_USERNAME",       # 登录账号（换取 JWT）
        "CORTEXFLOW_PASSWORD",
        "CORTEXFLOW_TOKEN",          # 或直接给现成 token

        # ── 邮件通知（AI 给主人发邮件，收件人锁定为 EMAIL_OWNER_TO）──
        "EMAIL_ENABLED", "EMAIL_SMTP_HOST", "EMAIL_SMTP_PORT", "EMAIL_SMTP_USE_SSL",
        "EMAIL_SMTP_USER", "EMAIL_SMTP_PASSWORD", "EMAIL_FROM_NAME",
        "EMAIL_OWNER_TO", "EMAIL_MIN_INTERVAL_SECONDS",

        # ── 语音识别（Whisper / Skydive 全双工）──
        "PERCEPTION_VOICE_ENABLED",
        "PERCEPTION_VOICE_MODEL",
        "PERCEPTION_VOICE_LANGUAGE",
        "PERCEPTION_VOICE_ENERGY_THRESHOLD",
        "PERCEPTION_VOICE_MAX_DURATION",
        "PERCEPTION_VOICE_BACKEND", "PERCEPTION_VOICE_API_KEY", "PERCEPTION_VOICE_API_URL",
        "PERCEPTION_VOICE_API_MODEL",
        "PERCEPTION_VOICE_REALTIME", "PERCEPTION_VOICE_VAD_THRESHOLD", "PERCEPTION_VOICE_SILENCE_DURATION",
        "OUTPUT_TTS_BACKEND", "OUTPUT_TTS_API_KEY", "OUTPUT_TTS_API_URL",
        "OUTPUT_TTS_API_MODEL", "OUTPUT_TTS_API_VOICE",

        # ── 声纹识别 ──
        "VOICEPRINT_ENABLED", "VOICEPRINT_THRESHOLD", "VOICEPRINT_AUTO_REGISTER",

        # ── 视觉模型与本地模型开机预加载 ──
        "VISION_BACKEND", "VISION_API_FORMAT", "VISION_API_URL", "VISION_API_KEY",
        "VISION_API_MODEL",
        "EMBEDDING_PRELOAD_ON_STARTUP",
        "CHAT_IMAGE_MODE",

        # ── 桌面宠物 ──
        "DESKTOP_PET_ENABLED",

        # ── 通用/桌面端设置（持久化到 settings.json，供桌面端消费）──
        "LAUNCH_AT_STARTUP", "PREVENT_SLEEP",
        "ALLOW_GEOLOCATION", "SHORTCUT_KEYS", "STORAGE_PATH",

        # ── 视频识别（图片视觉模型 + ffmpeg 分段采样）──
        "VIDEO_ANALYSIS_ENABLED", "VIDEO_SEGMENT_SECONDS", "VIDEO_FRAMES_PER_SEGMENT",
        "VIDEO_MAX_DURATION_SECONDS", "VIDEO_MAX_SIZE_MB", "VIDEO_MAX_TOTAL_FRAMES",
        "VIDEO_FRAME_WIDTH", "VIDEO_JPEG_QUALITY", "VIDEO_DESC_MAX_CHARS",
        "VIDEO_FFMPEG_PATH",
    }

    # 用户身份
    USER_NAME: str = "用户"  # 大模型知道谁在跟它说话
    USER_LANGUAGE: str = "zh"  # 用户界面语言（"zh"/"en"，大模型答复语言跟随此设置）
    PERSONA_PROMPTS: str = "{}"  # 自定义人设提示词（JSON: {role: prompt}，覆盖各角色默认【人格】）
    SYSTEM_PROMPT_OVERRIDES: str = "{}"  # 完整系统提示词覆盖（JSON: {role: prompt}，高级设置，完全控制 system prompt）

    # API 配置
    OPENAI_API_KEY: str = ""
    OPENAI_API_BASE_URL: str = "https://api.openai.com/v1"

    # 大模型（必须在 .env 或 ~/.cortex/settings.json 中配置）
    LARGE_MODEL_API_KEY: str = ""
    LARGE_MODEL_API_URL: str = ""
    LARGE_MODEL_NAME: str = ""
    LARGE_MODEL_API_FORMAT: str = ""  # "dashscope" / "openai" / 留空自动检测
    # 供应商名简化配置（如 "deepseek"/"gemini"/"anthropic"）。设置后自动补齐
    # URL / 格式 / 默认模型 / 密钥环境变量，见 config/providers/catalog.py
    LARGE_MODEL_PROVIDER: str = ""
    # Provider 目录里的环境变量密钥（如 NUMES_API_KEY）：显式 *_MODEL_API_KEY 为空时
    # 由 resolve_model_tier 按目录条目的 env_key 回退读取；定义成字段才能从
    # ~/.cortex/settings.json 覆盖 .env。当前接入 Numes 免费/无审查模型。
    NUMES_API_KEY: str = ""
    OPENROUTER_API_KEY: str = Field(default="", repr=False, exclude=True)

    # 中模型（必须在 .env 或 ~/.cortex/settings.json 中配置）
    MEDIUM_MODEL_API_KEY: str = ""
    MEDIUM_MODEL_API_URL: str = ""
    MEDIUM_MODEL_NAME: str = ""
    MEDIUM_MODEL_PROVIDER: str = ""

    # 小模型（必须在 .env 或 ~/.cortex/settings.json 中配置）
    SMALL_MODEL_API_KEY: str = ""
    SMALL_MODEL_API_URL: str = ""
    SMALL_MODEL_NAME: str = ""
    SMALL_MODEL_PROVIDER: str = ""

    # ── OpenRouter 聚合路由的上游供应商偏好 ──
    # 仅当对应层 API 走 OpenRouter 网关时生效。逗号分隔，按优先级依次尝试，
    # 以请求体 provider.order 发送给网关（如 "DeepInfra, Together"）；
    # 留空表示不指定，由 OpenRouter 自行负载均衡。对应设置页「OpenRouter 供应商」。
    LARGE_MODEL_OPENROUTER_SUPPLIER: str = ""
    MEDIUM_MODEL_OPENROUTER_SUPPLIER: str = ""
    SMALL_MODEL_OPENROUTER_SUPPLIER: str = ""

    # ── 各模型层思考模式 & 图片支持开关 ──
    LARGE_MODEL_ENABLE_THINKING: bool = True
    LARGE_MODEL_ENABLE_IMAGE: bool = True
    MEDIUM_MODEL_ENABLE_THINKING: bool = True
    MEDIUM_MODEL_ENABLE_IMAGE: bool = True
    SMALL_MODEL_ENABLE_THINKING: bool = True
    SMALL_MODEL_ENABLE_IMAGE: bool = True

    # ── 各模型输入上下文长度（token 数）──
    # 以设置模型 API 时的「输入上下文长度」为标准（0 = 使用全局 CONTEXT_WINDOW_SIZE）
    # 所有 token 控制（90% 总结阈值等）都以对应模型的实际上下文长度为基准，禁止硬编码
    LARGE_MODEL_CONTEXT_LENGTH: int = 0
    MEDIUM_MODEL_CONTEXT_LENGTH: int = 0
    SMALL_MODEL_CONTEXT_LENGTH: int = 0

    # ── 各模型最大输出 token 数（0 = 使用默认 40000）──
    LARGE_MODEL_MAX_TOKENS: int = 0
    MEDIUM_MODEL_MAX_TOKENS: int = 0
    SMALL_MODEL_MAX_TOKENS: int = 0

    # @link:block Settings_GetContextLength = Think
    def get_context_length(self, model_key: str = "") -> int:
        """按模型层级获取输入上下文长度（token 数）

        large → LARGE_MODEL_CONTEXT_LENGTH；supervisor → MEDIUM_*；expert → SMALL_*；
        0 / 未知层级 → 全局 CONTEXT_WINDOW_SIZE。
        """
        if model_key == "large":
            return self.LARGE_MODEL_CONTEXT_LENGTH or self.CONTEXT_WINDOW_SIZE or 128000
        if model_key == "supervisor":
            return self.MEDIUM_MODEL_CONTEXT_LENGTH or self.CONTEXT_WINDOW_SIZE or 128000
        if model_key == "expert":
            return self.SMALL_MODEL_CONTEXT_LENGTH or self.CONTEXT_WINDOW_SIZE or 128000
        return self.CONTEXT_WINDOW_SIZE or 128000

    # @link:block Settings_GetMaxTokens = Think
    def get_max_tokens(self, model_key: str = "") -> int:
        """按模型层级获取最大输出 token 数（0 表示未显式配置，回退默认）"""
        if model_key in ("large", "orchestrator"):
            return max(0, int(self.LARGE_MODEL_MAX_TOKENS or 0))
        if model_key in ("supervisor", "medium"):
            return max(0, int(self.MEDIUM_MODEL_MAX_TOKENS or 0))
        if model_key in ("expert", "small", "lite"):
            return max(0, int(self.SMALL_MODEL_MAX_TOKENS or 0))
        return 0

    # @link:block Settings_ResolveModelTier = Think
    def resolve_model_tier(self, tier: str = "large") -> dict:
        """解析某层模型的实际接入配置（最简配置：只填 *_MODEL_PROVIDER 即可）

        优先级（同层）: *_MODEL_PROVIDER 供应商目录 > 显式 API_URL/FORMAT。
        返回 dict: {provider, base_url, api_format, model, api_key}。
        未知供应商名回退显式配置。
        """
        field_map = {
            "large": ("LARGE_MODEL_PROVIDER", "LARGE_MODEL_API_URL",
                      "LARGE_MODEL_API_KEY", "LARGE_MODEL_API_FORMAT", "LARGE_MODEL_NAME"),
            "supervisor": ("MEDIUM_MODEL_PROVIDER", "MEDIUM_MODEL_API_URL",
                           "MEDIUM_MODEL_API_KEY", "", "MEDIUM_MODEL_NAME"),
            "expert": ("SMALL_MODEL_PROVIDER", "SMALL_MODEL_API_URL",
                       "SMALL_MODEL_API_KEY", "", "SMALL_MODEL_NAME"),
        }.get(tier)
        if not field_map:
            return {"provider": "", "base_url": "", "api_key": "", "api_format": "", "model": ""}

        p_f, u_f, k_f, fmt_f, m_f = field_map
        provider_name = getattr(self, p_f) or ""
        url = getattr(self, u_f) or ""
        key = getattr(self, k_f) or ""
        fmt = getattr(self, fmt_f) or "" if fmt_f else ""
        model = getattr(self, m_f) or ""

        if provider_name:
            from config.providers.catalog import get_spec
            spec = get_spec(provider_name)
            if spec is not None:
                if not key and spec.env_key and (not url or url.rstrip("/") == spec.base_url.rstrip("/")):
                    key = getattr(self, spec.env_key, "") or os.getenv(spec.env_key, "")
                return {
                    "provider": spec.name,
                    "base_url": url or spec.base_url,
                    "api_format": fmt or spec.api_format,
                    "model": model or spec.default_model,
                    "api_key": key,
                }
        return {
            "provider": provider_name,
            "base_url": url,
            "api_format": fmt,
            "model": model,
            "api_key": key,
        }



    # 视觉模型配置（仅支持云端 API，不再加载本地视觉模型）
    VISION_BACKEND: str = "api"
    VISION_API_URL: str = ""                       # 视觉 API 地址（留空则复用 OPENAI_API_BASE_URL）
    VISION_API_KEY: str = ""                       # 视觉 API Key（留空则复用 OPENAI_API_KEY）
    VISION_API_FORMAT: str = ""                    # API 格式: openai / dashscope / 留空自动检测
    VISION_API_MODEL: str = ""                     # 云端视觉模型名（如 gpt-4o, deepseek/deepseek-v4.1-flash）

    # 对话图片处理模式:
    #   当视觉 API 与文本 API 一致时，自动按标准多模态格式随文本消息一起发送；
    #   当视觉 API 与文本 API 不一致时，仅保留按需视觉工具，对话上传图片按本配置处理（describe/direct）。
    CHAT_IMAGE_MODE: str = "describe"

    # 默认视觉模型名回退（优先用上面的 VISION_API_MODEL）
    IMAGE_MODEL_NAME: str = ""

    # Embedding/RAG 配置
    EMBEDDING_MODEL: str = "paraphrase-multilingual-MiniLM-L12-v2"
    EMBEDDING_CACHE_FOLDER: str = "data/memory/embeddings/models"
    EMBEDDING_LOCAL_FILES_ONLY: bool = False
    EMBEDDING_PRELOAD_ON_STARTUP: bool = True  # True=启动时后台预加载 Embedding；False=按需首次检索再加载（省 ~500MB 启动内存）
    EMBEDDING_PRELOAD_BLOCKING: bool = False  # False=后台异步预热（大幅提速冷启动）；True=阻塞等待加载完成
    HF_MIRROR: str = ""

    # SQLite 数据库配置（默认，可直接打包）
    SQLITE_PATH: str = str(Path(__file__).resolve().parents[1] / "data" / "memory.db")

    # ── 事件记忆库（支持多记忆库切换/命名，见 get_memory_libs / switch_memory_lib）──
    MEMORY_DB_PATH: str = str(Path(__file__).resolve().parents[1] / "data" / "memory.db")
    MEMORY_FAISS_INDEX: str = str(Path(__file__).resolve().parents[1] / "data" / "events_faiss.index")
    MEMORY_ID_MAP: str = str(Path(__file__).resolve().parents[1] / "data" / "events_id_map.json")
    # ── 知识库（文档 RAG，独立于事件记忆；见 docs/KNOWLEDGE_BASE_DESIGN.md）──
    # 定位：只存稳定知识（规范/文档/说明），原文保真、带出处、不衰减。
    # 与事件记忆完全分离：独立 SQLite + 独立 FAISS 索引，不随 memory_libs 切库。
    KNOWLEDGE_ENABLED: bool = True
    KNOWLEDGE_DB_PATH: str = str(Path(__file__).resolve().parents[1] / "data" / "knowledge.db")
    KNOWLEDGE_FAISS_INDEX: str = str(Path(__file__).resolve().parents[1] / "data" / "knowledge_faiss.index")
    KNOWLEDGE_ID_MAP: str = str(Path(__file__).resolve().parents[1] / "data" / "knowledge_id_map.json")
    # 摄取根目录白名单（可配置多根）：换行/逗号/分号/系统路径分隔符分隔。
    # 相对路径按项目根解析；也允许写单个文件实现精确白名单。
    # ingest 只接受解析后落在这些根之下的路径，防路径穿越与误摄取。
    KNOWLEDGE_ROOTS: str = "docs"
    KNOWLEDGE_CHUNK_TOKENS: int = 400        # 单块目标 token 数
    KNOWLEDGE_CHUNK_OVERLAP: int = 80        # 相邻块重叠 token 数（按句边界对齐）
    KNOWLEDGE_MIN_CHUNK_TOKENS: int = 20     # 低于此值的碎片并入相邻块
    KNOWLEDGE_MAX_FILE_BYTES: int = 5_000_000
    KNOWLEDGE_MAX_CHUNKS_PER_FILE: int = 5000
    KNOWLEDGE_TOP_K: int = 5
    KNOWLEDGE_MIN_SEMANTIC: float = 0.30     # 向量路绝对相关性门槛（与记忆检索同口径）
    KNOWLEDGE_MAX_CHUNKS_PER_DOC: int = 3    # 单文档最多返回块数（防单文档刷屏）
    KNOWLEDGE_MAX_INJECT_TOKENS: int = 1200  # 注入 token 预算
    KNOWLEDGE_AUTO_INJECT: bool = True       # False 时仅允许显式工具调用
    # 启动时后台按哈希增量摄取 KNOWLEDGE_ROOTS（未变文件跳过，不阻塞启动）。
    # 关闭后库不会自动填充，需显式调用 knowledge_ingest 或 POST /knowledge/ingest。
    KNOWLEDGE_AUTO_INGEST: bool = True

    # 后台向量化 worker：保存事件后延迟 2s 在后台线程加载 embedding 模型并向量化。
    # 与主线程并发加载/推理 torch 有竞态（macOS 段错误），测试置 false 关闭。
    EMBEDDING_BACKGROUND_WORKER: bool = True

    MCP_SERVERS: str = ""  # JSON object: {"server": {"command": "...", "args": []}}

    # 系统配置
    # Q-9: Require explicit environment configuration in production
    APP_ENV: str = "development"

    # ── 可观测性（OpenTelemetry GenAI 规范 + 本地 SQLite Trace 瀑布库）──
    OBSERVABILITY_TRACE_ENABLED: bool = True
    OBSERVABILITY_TRACE_DB_PATH: str = str(Path(__file__).resolve().parents[1] / "data" / "traces.db")
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""

    # ── Context Engineering / Prompt Caching & Observation Masking ──
    PROMPT_CACHE_PREFIX_STABLE: bool = True
    PROMPT_CACHE_ANTHROPIC_EPHEMERAL: bool = True
    OBSERVATION_MASKING_ENABLED: bool = True
    OBSERVATION_MASKING_THRESHOLD_CHARS: int = MAX_TOOL_RESULT_CHARS

    # ── 安全护栏（默认兼容本机回环；非回环未配 Key 强制 fail-closed）──
    AUTH_FAIL_CLOSED: bool = False
    PLUGIN_AUTHORING_HTTP_ENABLED: bool = False
    EXEC_SANDBOX_MODE: str = "host"                 # host（本机默认）/ docker（无网只读隔离容器）
    EXEC_SANDBOX_DOCKER_IMAGE: str = "python:3.11-slim"
    WRITE_IDEMPOTENCY_ENABLED: bool = True
    WRITE_IDEMPOTENCY_TTL_SECONDS: int = 300
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"
    MAX_WORKERS: int = 10

    # 执行模式 — 控制安全门控行为
    # "plan":    只读 — 禁止所有写操作
    # "edit":    确认 — 写操作前需用户确认（LLM + 用户）
    # "yolo":    宽松 — 仅安全专家检测，跳过用户确认
    # "control": 用户完全控制 — MEDIUM+工具需用户单独确认，无LLM参与
    # 注意：身份/工具/人格/风格等由激活的 Skill 控制，执行模式仅决定安全门控策略
    EXECUTION_MODE: str = "edit"

    # 对话路线模式 — 由对话网关 (modules/thinking/chat_gateway.py) 在每条对话开始时读取
    # "agent":    完整多模型编排路线（默认，走 modules/thinking/api_stream）
    # "chatonly": 简化单模型对话路线（走 backend/，懒加载，不影响其他模块）
    CORTEX_MODE: str = "agent"

    # 上下文窗口配置
    # CONTEXT_WINDOW_SIZE: 大模型上下文窗口大小（token 数）
    #   qwen-max: 128K, deepseek-v4: 128K, gpt-4o: 128K, claude-3.5: 200K
    #   按实际使用的模型设置，不要低于模型真实窗口
    CONTEXT_WINDOW_SIZE: int = 128000
    # CONTEXT_LIMIT_MODE: 会话历史注入模型的裁剪口径（设置页「上下文管理」可调）
    #   "ratio"    不设条数/token 上限，占用达到窗口的 CONTEXT_COMPRESS_RATIO 比例才裁剪（默认）
    #   "messages" 最多注入 CHAT_CONTEXT_MAX_MESSAGES 条对话（0 = 不限）
    #   "tokens"   最多注入 CHAT_CONTEXT_MAX_TOKENS 个 token（0 = 不限）
    CONTEXT_LIMIT_MODE: str = "ratio"
    # CONTEXT_COMPRESS_RATIO: ratio 模式下，上下文占用达到窗口的该比例才触发裁剪
    #   0.8 = 用到窗口的 80% 才把更早的消息移出注入范围（不删除，前端仍可见）
    CONTEXT_COMPRESS_RATIO: float = 0.8

    # API 认证
    SIMPLE_API_KEY: str = ""                   # HTTP API 认证密钥（所有外部端点统一使用 X-API-Key）
    ALLOWED_CORS_ORIGINS: str = "http://localhost:3000,http://localhost:8000"

    # 服务端口
    SERVER_PORT: int = 8080

    # 日志
    LOGGING_ENABLED: bool = True

    # ── 纯对话（chatonly）兼容字段（原 backend/config/settings 并入，统一基础设施）──
    MODEL_MAX_TOKENS: int = 8192
    MODEL_TEMPERATURE: float = 0.7
    MEMORY_REDUCE_ENABLED: bool = True
    CHAT_CONTEXT_MAX_MESSAGES: int = 20   # messages 模式：最多注入条数（0 = 不限）
    CHAT_CONTEXT_MAX_TOKENS: int = 32000  # tokens 模式：最多注入 token 数（0 = 不限）
    CHAT_SUMMARY_TRIGGER_TOKENS: int = 32000  # 触发自动总结的上下文Token阈值（超出时调模型总结）

    # ── 因果记忆（backend 并入）──
    CAUSAL_DB_PATH: str = "data/causal.db"
    CAUSAL_MAX_ANCHORS: int = 3
    CAUSAL_MAX_NEIGHBORS_PER_HOP: int = 10
    CAUSAL_MAX_TREE_DEPTH: int = 4
    CAUSAL_MAX_EVENTS_RECALL: int = 30
    CAUSAL_MIN_CONFIDENCE: float = 0.2

    # ── 身份（backend 并入）──
    ASSISTANT_NAME: str = "Cortex"

    # ── 桌面宠物（桌宠）──
    DESKTOP_PET_ENABLED: bool = False            # 是否启用桌宠（默认关闭；需要时在桌宠页开启；独立页面形态，人设/API/记忆见桌宠页配置）

    # ── 前端 UI 设置（原 backend ~/.cortex-mini/settings.json 持久化，并入主 settings）──
    launch_at_startup: bool = True
    prevent_sleep: bool = False
    allow_geolocation: bool = False
    shortcut_keys: str = "⌥ + T"
    storage_path: str = ""
    WORKSPACE_DIR: str = ""                      # 工作区目录（空字符串 = 不限制；非空 = 限定目录绝对路径）

# @link:block FnConfigSettingsValidateWorkspaceDir_d7ec46 = Structure
    @field_validator("WORKSPACE_DIR")
    @classmethod
    def validate_workspace_dir(cls, v: str) -> str:
        raw = (v or "").strip()
        if not raw:
            return ""
        p = Path(raw).expanduser().resolve()
        if not p.exists():
            raise ValueError(f"工作区目录不存在: {p}")
        if not p.is_dir():
            raise ValueError(f"工作区路径必须是文件夹，不能是文件: {p}")
        return str(p)

# @link:block FnConfigSettingsEffectiveWorkspaceDir_2e48c2 = Structure
    @property
    def effective_workspace_dir(self) -> str:
        """生效的工作区目录绝对路径；空字符串表示不限制工作区。"""
        raw = (self.WORKSPACE_DIR or "").strip()
        if not raw:
            return ""
        return str(Path(raw).expanduser().resolve(strict=False))

# @link:block FnConfigSettingsEffectiveExecutionMode_4f38a7 = Structure
    @property
    def effective_execution_mode(self) -> str:
        """实际执行模式"""
        return self.EXECUTION_MODE

# @link:block FnConfigSettingsIsDelegationAvailable_30a610 = Structure
    @property
    def is_delegation_available(self) -> bool:
        """委托是否可用（始终可用，由 Skill ToolRules 控制可见性）"""
        return True

    # @link:block Settings_GetPersona = Think
    def get_persona(self, role: str) -> str:
        """获取指定角色的自定义人设（未设置返回空串）。

        存储：~/.cortex/personas.yaml（personas: {role: prompt}）；
        兼容旧数据：settings.json 的 PERSONA_PROMPTS。
        """
        data = self._load_personas_yaml()
        val = (data.get("personas", {}).get(role) or "").strip()
        if val:
            return val
        import json
        try:
            old = json.loads(self.PERSONA_PROMPTS or "{}")
            return (old.get(role) or "").strip()
        except (TypeError, ValueError):
            return ""

# @link:block FnConfigSettingsComposePersona_fbfdbf = Structure
    @staticmethod
    def _compose_persona(personality: str, speaking_style: str = "",
                         expertise=None) -> str:
        """把人设字段（人格/风格/擅长）拼成文本（统一人设存储的展示格式）"""
        parts = [personality or ""]
        if speaking_style:
            parts.append(f"【风格】{speaking_style}")
        if expertise:
            if isinstance(expertise, str):
                ex = [x.strip() for x in expertise.split(",") if x.strip()]
            elif isinstance(expertise, list):
                ex = [str(x).strip() for x in expertise if x]
            else:
                ex = [str(expertise)]
            if ex:
                parts.append(f"【擅长】{'、'.join(ex)}")
        return "\n".join(x for x in parts if x and x.strip())

    # @link:block Settings_GetRolePersona = Think
    def get_role_persona(self, role: str) -> str:
        """统一角色人设入口——对话与心理活动共用（一套人设，改一处生效）。

        优先级：用户自定义 personas.yaml personas[role] → 自定义 agent
        （personality+风格+擅长）→ roles.yaml 内置 → 空。
        只返回人设文本（身份描述），不含工具定义/能力表。
        """
        p = self.get_persona(role)
        if p:
            return p
        ca = self.get_custom_agent(role)
        if ca:
            text = self._compose_persona(
                ca.get("personality", ""),
                ca.get("speaking_style", ""),
                ca.get("expertise") or [],
            )
            if text:
                return text
        return self._roles_yaml_persona(role)

# @link:block FnConfigSettingsRolesYamlPersona_6f6878 = Structure
    def _roles_yaml_persona(self, role: str) -> str:
        """roles.yaml 内置角色人设（兜底）"""
        try:
            import yaml
            from pathlib import Path
            roles_file = Path(__file__).resolve().parents[1] / "config" / "prompts" / "roles.yaml"
            data = yaml.safe_load(roles_file.read_text(encoding="utf-8"))
            r = data.get("roles", {}).get(role, {})
            return self._compose_persona(
                r.get("personality", ""),
                r.get("speaking_style", ""),
                r.get("expertise") or [],
            )
        except Exception:
            return ""

    # @link:block Settings_GetSystemOverride = Think
    def get_system_override(self, role: str) -> str:
        """获取指定角色的完整系统提示词覆盖（未设置返回空串）"""
        data = self._load_personas_yaml()
        return (data.get("system_overrides", {}).get(role) or "").strip()

# @link:block FnConfigSettingsSetPersonaAndOverride_a62dfc = Structure
    def set_persona_and_override(self, role: str, prompt: str, system_override: str = None) -> dict:
        """原子写入 persona + system_override（同一请求内避免两次独立写入的竞态）"""
        prompt = (prompt or "").strip()
# @link:block FnConfigSettingsM_e1c5e7 = Structure
        def _m(data):
            personas = data.setdefault("personas", {})
            if prompt:
                personas[role] = prompt
            else:
                personas.pop(role, None)
            if system_override is not None:
                overrides = data.setdefault("system_overrides", {})
                so = (system_override or "").strip()
                if so:
                    overrides[role] = so
                else:
                    overrides.pop(role, None)
            return {
                "persona": personas.get(role, ""),
                "system_override": (data.get("system_overrides", {}).get(role) or "").strip(),
            }
        return self._modify_personas_yaml(_m)

# @link:block FnConfigSettingsGetRoleTools_871fa3 = Structure
    def get_role_tools(self, role: str) -> dict:
        """获取角色工具权限覆盖 {whitelist: [], blacklist: []}（未配置返回 {}）"""
        data = self._load_personas_yaml()
        rt = data.get("role_tools", {}).get(role)
        return rt if isinstance(rt, dict) else {}

# @link:block FnConfigSettingsSetRoleTools_dd59bd = Structure
    def set_role_tools(self, role: str, cfg: dict) -> dict:
        """设置角色工具权限覆盖 {whitelist: [], blacklist: []}（空则清除），写入 yaml"""
# @link:block FnConfigSettingsM_5562d8 = Structure
        def _m(data):
            rt = data.setdefault("role_tools", {})
            if cfg and isinstance(cfg, dict) and (cfg.get("whitelist") or cfg.get("blacklist")):
                rt[role] = {
                    "whitelist": list(cfg.get("whitelist") or []),
                    "blacklist": list(cfg.get("blacklist") or []),
                }
            else:
                rt.pop(role, None)
            return rt.get(role, {})
        return self._modify_personas_yaml(_m)

# @link:block FnConfigSettingsGetModelParams_02f8a5 = Structure
    def get_model_params(self, role: str) -> dict:
        """获取角色模型参数覆盖 {temperature, max_tokens}（未配置返回 {}）"""
        data = self._load_personas_yaml()
        mp = data.get("model_params", {}).get(role)
        return mp if isinstance(mp, dict) else {}

# @link:block FnConfigSettingsSetModelParams_49ed9a = Structure
    def set_model_params(self, role: str, cfg: dict) -> dict:
        """设置角色模型参数覆盖（空则清除），写入 yaml"""
# @link:block FnConfigSettingsM_a69547 = Structure
        def _m(data):
            mp = data.setdefault("model_params", {})
            if cfg and isinstance(cfg, dict):
                cleaned = {k: v for k, v in cfg.items() if v is not None and v != ""}
                if cleaned:
                    mp[role] = cleaned
                else:
                    mp.pop(role, None)
            else:
                mp.pop(role, None)
            return mp.get(role, {})
        return self._modify_personas_yaml(_m)

# @link:block FnConfigSettingsGetRoleSkills_b37e1b = Structure
    def get_role_skills(self, role: str) -> List[str]:
        """获取角色可见技能白名单（[]=全部；["*"]=全部；其他=仅列出的技能 id）"""
        data = self._load_personas_yaml()
        rs = data.get("role_skills", {}).get(role)
        if rs is None:
            return []
        return list(rs) if isinstance(rs, list) else []

# @link:block FnConfigSettingsSetRoleSkills_fadfae = Structure
    def set_role_skills(self, role: str, skill_ids: List[str]) -> List[str]:
        """设置角色可见技能白名单（空/含 * 表示全部）"""
        ids = list(skill_ids or [])
# @link:block FnConfigSettingsM_d2e9fa = Structure
        def _m(data):
            rs = data.setdefault("role_skills", {})
            if ids:
                rs[role] = ids
            else:
                rs.pop(role, None)
            return list(rs.get(role, []))
        return self._modify_personas_yaml(_m)

# @link:block FnConfigSettingsGetForcedSkill_5d51be = Structure
    def get_forced_skill(self) -> str:
        """获取全局强制技能 id（非空时所有对话必须使用该技能，不可切换/停用）"""
        data = self._load_personas_yaml()
        return str(data.get("forced_skill") or "").strip()

# @link:block FnConfigSettingsSetForcedSkill_335a9d = Structure
    def set_forced_skill(self, skill_id: str) -> str:
        """设置全局强制技能 id（空串清除）。返回当前生效值。"""
        skill_id = (skill_id or "").strip()
# @link:block FnConfigSettingsM_05f98c = Structure
        def _m(data):
            if skill_id:
                data["forced_skill"] = skill_id
            else:
                data.pop("forced_skill", None)
            return data.get("forced_skill", "")
        return self._modify_personas_yaml(_m)

    # ── 自定义 Agent 管理（用户在前端新增的 agent，存 personas.yaml）──

    # @link:block Settings_GetCustomAgents = Think
    def get_custom_agents(self) -> list:
        """获取所有自定义 agent 列表"""
        data = self._load_personas_yaml()
        agents = data.get("custom_agents", {})
        if isinstance(agents, dict):
            return list(agents.values())
        return []

# @link:block FnConfigSettingsGetCustomAgent_6a18a6 = Structure
    def get_custom_agent(self, role: str) -> Optional[dict]:
        """获取指定自定义 agent"""
        data = self._load_personas_yaml()
        agent = data.get("custom_agents", {}).get(role)
        return agent if isinstance(agent, dict) else None

    # @link:block Settings_SetCustomAgent = Guard
    def set_custom_agent(self, role: str, agent_data: dict) -> dict:
        """新增或更新自定义 agent"""
        agent_data["role"] = role
# @link:block FnConfigSettingsM_695597 = Structure
        def _m(data):
            custom = data.setdefault("custom_agents", {})
            custom[role] = agent_data
            return custom[role]
        result = self._modify_personas_yaml(_m)
        self._invalidate_identity_cache()
        return result

# @link:block FnConfigSettingsDeleteCustomAgent_cbc7ae = Structure
    def delete_custom_agent(self, role: str) -> bool:
        """删除自定义 agent（内置 agent 不可删），同时清理该角色的 persona/override/tools/params"""
# @link:block FnConfigSettingsM_fb33e2 = Structure
        def _m(data):
            custom = data.get("custom_agents", {})
            if role not in custom:
                return False
            del custom[role]
            for section, key in [("personas", role), ("system_overrides", role)]:
                data.get(section, {}).pop(key, None)
            for section in ("role_tools", "model_params", "role_skills"):
                data.get(section, {}).pop(role, None)
            return True
        result = self._modify_personas_yaml(_m)
        self._invalidate_identity_cache()
        return result

# @link:block FnConfigSettingsInvalidateIdentityCache_fe0f44 = Structure
    @staticmethod
    def _invalidate_identity_cache():
        """身份表缓存失效（自定义 agent 变更后 get_identities 需反映最新合并）"""
        try:
            import modules.thinking.identity as _ident
            _ident._merged_identities = None
        except ImportError as e:
            # YAML 已写入但缓存没失效 → 新 agent/persona 要重启才生效
            logger.warning(f"[_invalidate_identity_cache] 身份缓存未失效，本次变更可能不生效: {e}", exc_info=True)

# @link:block FnConfigSettingsSetAgentActive_86c624 = Structure
    def set_agent_active(self, role: str, active: bool) -> None:
        """设置 agent 启用/禁用状态"""
# @link:block FnConfigSettingsM_9d552b = Structure
        def _m(data):
            active_map = data.setdefault("agent_active", {})
            active_map[role] = active
        self._modify_personas_yaml(_m)
        self._invalidate_identity_cache()

# @link:block FnConfigSettingsDeactivateAndSetActive_9c156a = Structure
    def deactivate_and_set_active(self, role: str, tier: str, builtin_roles: dict, active: bool) -> None:
        """原子操作：停用同层其他 + 设置当前 agent 启用状态"""
# @link:block FnConfigSettingsM_a7081c = Structure
        def _m(data):
            active_map = data.setdefault("agent_active", {})
            if active and tier == "large":
                for key, info in builtin_roles.items():
                    if key != role and info.get("tier") == tier:
                        active_map[key] = False
                for ca in data.get("custom_agents", {}).values():
                    if isinstance(ca, dict) and ca.get("role") != role and ca.get("tier") == tier:
                        active_map[ca["role"]] = False
            active_map[role] = active
        self._modify_personas_yaml(_m)
        self._invalidate_identity_cache()

    # @link:block Settings_GetAgentActive = Think
    def get_agent_active(self, role: str) -> bool:
        """获取 agent 启用状态（默认 True）"""
        data = self._load_personas_yaml()
        active_map = data.get("agent_active", {})
        return active_map.get(role, True)

    # ── 人设预设管理（保存/加载/删除预设）──

# @link:block FnConfigSettingsGetPersonaPresets_56d8aa = Structure
    def get_persona_presets(self) -> list:
        """获取所有人设预设列表"""
        data = self._load_personas_yaml()
        presets = data.get("persona_presets", {})
        if isinstance(presets, dict):
            # presets = {id: {name, personas, ...}}；按 key 迭代（旧代码对 values() 的 dict 解包会 500）
            return [{"id": pid, **preset} for pid, preset in presets.items()] if presets else []
        return []

# @link:block FnConfigSettingsSavePersonaPreset_b37cbc = Structure
    def save_persona_preset(self, preset_id: str, name: str, personas: dict) -> dict:
        """保存人设预设（覆盖同 id）"""
        preset_data = {"id": preset_id, "name": name, "personas": personas}
# @link:block FnConfigSettingsM_bbd163 = Structure
        def _m(data):
            presets = data.setdefault("persona_presets", {})
            presets[preset_id] = preset_data
            return preset_data
        return self._modify_personas_yaml(_m)

# @link:block FnConfigSettingsDeletePersonaPreset_aadd87 = Structure
    def delete_persona_preset(self, preset_id: str) -> bool:
        """删除人设预设"""
# @link:block FnConfigSettingsM_1a83da = Structure
        def _m(data):
            presets = data.get("persona_presets", {})
            if preset_id in presets:
                del presets[preset_id]
                return True
            return False
        return self._modify_personas_yaml(_m)

# @link:block FnConfigSettingsApplyPersonaPreset_909406 = Structure
    def apply_persona_preset(self, preset_id: str) -> bool:
        """应用人设预设（将预设中的所有人设写入 personas）"""
# @link:block FnConfigSettingsM_5c0e53 = Structure
        def _m(data):
            preset = (data.get("persona_presets", {}) or {}).get(preset_id)
            if not isinstance(preset, dict):
                return False
            personas = data.setdefault("personas", {})
            for role, prompt in (preset.get("personas") or {}).items():
                if prompt:
                    personas[role] = prompt
                else:
                    personas.pop(role, None)
            return True
        return self._modify_personas_yaml(_m)


# @link:block FnConfigSettingsPersonasYamlPath_91ac7a = Structure
    @property
    def _personas_yaml_path(self):
        return Path.home() / ".cortex" / "personas.yaml"

# @link:block FnConfigSettingsLoadPersonasYaml_de2b27 = Structure
    def _load_personas_yaml(self) -> dict:
        """读取 ~/.cortex/personas.yaml

        Returns:
            dict: 文件内容（文件不存在时返回 {}）

        Raises:
            RuntimeError: 文件存在但无法读取/解析（防并发写半写或 YAML 损坏时静默返回 {} 导致后续写入清空数据）
        """
        import yaml
        import time
        path = self._personas_yaml_path
        if not path.exists():
            return {}
        last_err = None
        for attempt in range(2):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    # 文件内容不是 dict（如纯字符串）→ 当作空，但不抛异常（旧文件兼容）
                    return {}
                return data
            except Exception as e:
                last_err = e
                if attempt == 0:
                    # 并发写可能读到半写 → 稍等后重试一次
                    time.sleep(0.05)
        # 两次都失败 → 抛异常，阻止后续 _modify_personas_yaml 基于空字典写入清空数据
        raise RuntimeError(
            f"personas.yaml 存在但无法读取（可能并发写半写或 YAML 损坏）: {path}"
        ) from last_err

# @link:block FnConfigSettingsModifyPersonasYaml_acbd80 = Structure
    def _modify_personas_yaml(self, mutator: Callable[[dict], _T]) -> _T:
        """原子 read-modify-write: 锁覆盖整个周期，防止并发覆盖

        Raises:
            RuntimeError: 文件存在但无法读取（_load_personas_yaml 抛出）
        """
        with _PERSONAS_YAML_LOCK:
            # 进程内锁之外再加跨进程文件锁（多进程并发写 ~/.cortex 见 docs/ERRORS_AND_FIXES.md §96）。
            # 锁文件 = personas.yaml 路径 + ".lock"，由 faiss_lock 自动追加，不触碰数据文件本身。
            # 导入失败（如 utils 不可用）时降级为仅线程锁，绝不因加锁失败而中断写入。
            import contextlib
            try:
                from utils.faiss_lock import faiss_file_lock
                _file_lock: "contextlib.AbstractContextManager[object]" = faiss_file_lock(
                    self._personas_yaml_path
                )
            except Exception as _lock_err:
                logger.debug(f"[_modify_personas_yaml] faiss_file_lock 不可用，降级为仅线程锁: {_lock_err}")
                _file_lock = contextlib.nullcontext()
            with _file_lock:
                data = self._load_personas_yaml()
                result = mutator(data)
                self._save_personas_yaml(data)
                return result

# @link:block FnConfigSettingsSavePersonasYaml_a5f818 = Structure
    def _save_personas_yaml(self, data: dict) -> bool:
        """写入 ~/.cortex/personas.yaml（原子写，调用方需持有 _PERSONAS_YAML_LOCK）"""
        import yaml
        import os
        path = self._personas_yaml_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        content = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        try:
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, path)
        except (OSError, UnicodeError, ValueError, TypeError):
            # 写入失败 → 清理残留 tmp 文件，防止下次读到半写
            try:
                tmp.unlink(missing_ok=True)
            except (OSError, RuntimeError, AttributeError, ValueError) as _swallowed_err:
                logger.debug(f"[_save_personas_yaml] ignored Exception: {_swallowed_err}")
            raise
        return True

# @link:block FnConfigSettingsEffectiveVisionApiUrl_17d3c5 = Structure
    @property
    def effective_vision_api_url(self) -> str:
        """视觉 API 地址（VISION_API_URL → OPENAI_API_BASE_URL）"""
        return self.VISION_API_URL or self.OPENAI_API_BASE_URL

# @link:block FnConfigSettingsEffectiveVisionApiKey_f1459b = Structure
    @property
    def effective_vision_api_key(self) -> str:
        """视觉 API Key（VISION_API_KEY → OPENAI_API_KEY）"""
        if self.VISION_API_KEY:
            return self.VISION_API_KEY
        if self.effective_vision_api_url.rstrip("/") != self.OPENAI_API_BASE_URL.rstrip("/"):
            return ""
        return self.OPENAI_API_KEY

# @link:block FnConfigSettingsEffectiveVisionApiModel_d63ca8 = Structure
    @property
    def effective_vision_api_model(self) -> str:
        """视觉 API 模型名（VISION_API_MODEL → IMAGE_MODEL_NAME）

        根据 API URL 自动调整模型名：
        - DeepSeek API → deepseek-v4-flash
        - OpenAI API → gpt-4o
        - 其他 → IMAGE_MODEL_NAME
        """
        if self.VISION_API_MODEL:
            return self.VISION_API_MODEL

        api_url = (self.VISION_API_URL or self.OPENAI_API_BASE_URL or "").lower()

        # 根据 API URL 自动调整模型名
        if "deepseek" in api_url:
            return "deepseek-v4-flash"
        elif "openai" in api_url or "openai" not in api_url:
            # OpenAI 或未知 API 使用 gpt-4o
            return self.IMAGE_MODEL_NAME

        # 不可达：elif 条件是恒真式（A or A'），保留作防御
        return self.IMAGE_MODEL_NAME  # pragma: no cover

# @link:block FnConfigSettingsVisionMatchesTextApi_4e81d2 = Structure
    def vision_matches_text_api(
        self,
        tier: str = "large",
        *,
        api_url: str = "",
        api_key: str = "",
        model_name: str = "",
    ) -> bool:
        """判断云端视觉 API 与指定文本模型 API 是否为同一服务与同一模型。

        - 一致时：图片/截图可直接随文本消息按标准多模态格式（image_url / image）一并发送，
          无需单独再调一次视觉模型。
        - 不一致时：不再自动调用视觉模型，仅保留按需工具（如 understand_screen）。
        """
        def _norm_url(u: str) -> str:
            s = (u or "").strip().rstrip("/").lower()
            for suffix in ("/chat/completions", "/messages", "/responses"):
                if s.endswith(suffix):
                    s = s[: -len(suffix)].rstrip("/")
            return s

        def _norm_key(k: str) -> str:
            s = (k or "").strip()
            if s.lower().startswith("bearer "):
                s = s[7:].strip()
            return s

        def _norm_model(m: str) -> str:
            return (m or "").strip().lower()

        v_url = _norm_url(self.effective_vision_api_url)
        v_key = _norm_key(self.effective_vision_api_key)
        v_model = _norm_model(self.effective_vision_api_model)
        if not (v_url and v_key and v_model):
            return False

        tier_map = {
            "large": "large", "orchestrator": "large",
            "medium": "supervisor", "supervisor": "supervisor",
            "small": "expert", "expert": "expert",
        }
        norm_tier = tier_map.get(str(tier or "large").lower(), "large")
        base = self.resolve_model_tier(norm_tier)
        fallback_url = base.get("base_url") or self.OPENAI_API_BASE_URL or ""
        fallback_key = base.get("api_key") or self.OPENAI_API_KEY or ""
        fallback_model = base.get("model") or ""
        if api_url or api_key or model_name:
            t_url = _norm_url(api_url or fallback_url)
            t_key = _norm_key(api_key or fallback_key)
            t_model = _norm_model(model_name or fallback_model)
        else:
            t_url = _norm_url(fallback_url)
            t_key = _norm_key(fallback_key)
            t_model = _norm_model(fallback_model)

        return bool(t_url and t_key and t_model and v_url == t_url and v_key == t_key and v_model == t_model)

# @link:block FnConfigSettingsValidateServerPort_793d8c = Structure
    @field_validator("SERVER_PORT")
    @classmethod
    def validate_server_port(cls, v: int) -> int:
        if not (1024 <= v <= 65535):
            raise ValueError(f"SERVER_PORT must be between 1024 and 65535, got {v}")
        return v

# @link:block FnConfigSettingsValidateCompressRatio_c1f877 = Structure
    @field_validator("CONTEXT_COMPRESS_RATIO")
    @classmethod
    def validate_compress_ratio(cls, v: float) -> float:
        if not (0.05 <= v <= 0.95):
            raise ValueError(f"CONTEXT_COMPRESS_RATIO must be between 0.05 and 0.95, got {v}")
        return v

# @link:block FnConfigSettingsValidateContextLimitMode_5c2449 = Structure
    @field_validator("CONTEXT_LIMIT_MODE")
    @classmethod
    def validate_context_limit_mode(cls, v: str) -> str:
        allowed = {"ratio", "messages", "tokens"}
        if str(v).lower() not in allowed:
            raise ValueError(f"CONTEXT_LIMIT_MODE must be one of ratio/messages/tokens, got '{v}'")
        return str(v).lower()

# @link:block FnConfigSettingsValidateContextLimitNonNegative_65d7e6 = Structure
    @field_validator("CHAT_CONTEXT_MAX_MESSAGES", "CHAT_CONTEXT_MAX_TOKENS")
    @classmethod
    def validate_context_limit_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError(f"context limit must be >= 0 (0 = unlimited), got {v}")
        return v

    @field_validator("LARGE_MODEL_MAX_TOKENS", "MEDIUM_MODEL_MAX_TOKENS", "SMALL_MODEL_MAX_TOKENS")
    @classmethod
    def validate_model_max_tokens_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError(f"model max tokens must be >= 0 (0 = default), got {v}")
        return v

# @link:block FnConfigSettingsValidateExecutionMode_524ad0 = Structure
    @field_validator("EXECUTION_MODE")
    @classmethod
    def validate_execution_mode(cls, v: str) -> str:
        allowed = {"plan", "edit", "yolo", "control", "nocheck"}
        if v.lower() not in allowed:
            raise ValueError(f"EXECUTION_MODE must be one of plan/edit/yolo/control/nocheck, got '{v}'")
        return v.lower()

    @field_validator("CORTEX_MODE")
    @classmethod
    def validate_cortex_mode(cls, v: str) -> str:
        raw = str(v or "").strip().lower()
        if raw in ("chatonly", "chat_only", "chat-only"):
            return "chatonly"
        if raw in ("agent", "risk"):
            return raw
        raise ValueError(f"CORTEX_MODE must be one of agent/chatonly/risk, got '{v}'")

    # @link:block Settings_ValidateProduction = Guard
    def validate_production(self) -> None:
        """Q-9: Validate critical settings for production deployment"""
        if self.APP_ENV == "production":
            critical_settings = {
                "LARGE_MODEL_API_KEY": "Large model API key",
                "SIMPLE_API_KEY": "HTTP API authentication key",
            }
            missing = [name for name, desc in critical_settings.items()
                      if not getattr(self, name, "")]
            if missing:
                raise ValueError(
                    f"Production deployment requires: {', '.join(missing)}"
                )

        # 任何环境下都校验模型配置完整性
        missing_model = []
        for tier in ("LARGE", "MEDIUM", "SMALL"):
            for field in ("API_KEY", "API_URL", "NAME"):
                key = f"{tier}_MODEL_{field}"
                if not getattr(self, key, ""):
                    missing_model.append(key)
        if missing_model:
            logger.warning("以下模型配置项未设置，请在 .env 中配置: %s", ", ".join(missing_model))

    # 模型配置
    MODEL_TIMEOUT: int = 600  # 模型 HTTP 请求超时（秒），可被各模型配置覆盖
    # 推理型大模型（如 moonshotai/kimi-k3）首个 token 前有长达 1~3 分钟的静默思考期，
    # 需给足总超时与静默读取超时，否则会报 "Timeout on reading data from socket"。
    MODEL_THINK_TIMEOUT: float = 300  # 单次思考的“静默”超时（秒）：AI 无任何产出超过该时长才中止/重试，有产出（token/工具/控制指令）自动重新计时；上一级大模型可自主设置
    MODEL_THINK_MAX_WALL: float = 3600  # 单次思考轮次的整体墙钟上限（秒），0=不限制；防止无限工具循环
    TOOL_CALL_TIMEOUT: float = 600  # 单个工具调用超时（秒），独立计时，不计入 AI 的静默时间

    # ── 搜索配置 ──────────────────────────────────────────
    # 搜索引擎优先级（逗号分隔），按序尝试，首个成功的返回。
    # 可选: tavily / exa / bocha / searxng / ddg_html / ddg_lite / ddg_api / sogou / bing_cn / baidu
    SEARCH_ENGINE_PRIORITY: str = "tavily,exa,bocha,ddg_html,ddg_lite,ddg_api,sogou,bing_cn,baidu"
    # searXNG 实例地址（自部署元搜索引擎），配置后 SEARCH_ENGINE_PRIORITY 含 searxng 时优先用其 JSON API
    SEARXNG_URL: str = ""
    # API 搜索 Key（逗号分隔多 Key 自动轮换，抄 Cherry ApiKeyRotationState）
    SEARCH_TAVILY_KEY: str = ""
    SEARCH_EXA_KEY: str = ""
    SEARCH_BOCHA_KEY: str = ""

    # ── CortexFlow 工作流引擎 ─────────────────────────────
    # 外部工作流编排服务地址（写成 http://host:9000 即可，工具会自动补 /api）
    CORTEXFLOW_URL: str = "http://127.0.0.1:9000"
    # 认证：cortexflow 默认开启 JWT 登录。填账号密码由工具自动换取并缓存 token；
    # 或直接填现成 token。服务端以 CORTEXFLOW_DISABLE_AUTH=1 运行时三者都可留空。
    CORTEXFLOW_USERNAME: str = ""
    CORTEXFLOW_PASSWORD: str = ""
    CORTEXFLOW_TOKEN: str = ""

    # ── 邮件通知（send_owner_email 工具，仅可发往主人预设邮箱）──
    EMAIL_ENABLED: bool = True
    EMAIL_SMTP_HOST: str = ""          # 如 smtp.qq.com / smtp.163.com / smtp.gmail.com
    EMAIL_SMTP_PORT: int = 465         # SSL 默认 465，STARTTLS 通常为 587
    EMAIL_SMTP_USE_SSL: bool = True    # True 走 SMTP_SSL，False 走 SMTP + STARTTLS
    EMAIL_SMTP_USER: str = ""          # 发件邮箱账号
    EMAIL_SMTP_PASSWORD: str = ""      # SMTP 授权码/应用专用密码（含 PASSWORD 自动按敏感项保护）
    EMAIL_FROM_NAME: str = "Cortex AI" # 发件人显示名
    EMAIL_OWNER_TO: str = ""           # 主人收件邮箱（支持逗号分隔多个自有邮箱）
    EMAIL_MIN_INTERVAL_SECONDS: int = 60  # 防刷屏冷却间隔（秒）

    # @link:block Settings_GetSearchEngines = Think
    def get_search_engines(self) -> "list[str]":
        """解析搜索引擎优先级配置为有序列表（去重、过滤非法项）"""
        allowed = {"tavily", "exa", "bocha", "searxng", "ddg_html", "ddg_lite", "ddg_api", "sogou", "bing_cn", "baidu"}
        raw = (self.SEARCH_ENGINE_PRIORITY or "").strip()
        seen = []
        for part in raw.split(","):
            eng = part.strip().lower()
            if eng and eng in allowed and eng not in seen:
                seen.append(eng)
        # 兜底：未配置或全非法时用默认顺序
        if not seen:
            seen = ["ddg_html", "ddg_lite", "ddg_api", "sogou", "bing_cn", "baidu"]
        return seen

    # ── 语音识别（STT / Skydive 全双工语音） ──────────────────────────
    PERCEPTION_VOICE_ENABLED: bool = True              # 语音输入总开关
    PERCEPTION_VOICE_MODEL: str = "tiny"               # Whisper 模型大小 (tiny/base/small/medium/large)
    PERCEPTION_VOICE_LANGUAGE: str = "zh"              # 语音识别语言
    PERCEPTION_VOICE_ENERGY_THRESHOLD: int = 300       # 静音能量阈值（越低越灵敏）
    PERCEPTION_VOICE_MAX_DURATION: float = 60.0        # 单次录音最大时长（秒）
    PERCEPTION_VOICE_BACKEND: str = "local"            # local=本地 Whisper / api=云端 API（OpenAI 兼容）
    PERCEPTION_VOICE_API_KEY: str = ""                 # 云端 STT API Key
    PERCEPTION_VOICE_API_URL: str = ""                 # 云端 STT 地址（留空用 https://api.openai.com/v1/audio/transcriptions）
    PERCEPTION_VOICE_API_MODEL: str = ""               # 云端 STT 模型名（留空用 whisper-1）

    # ── 实时语音（Skydive 全双工默认开启） ──────────────────────────
    PERCEPTION_VOICE_REALTIME: bool = True              # 实时语音总开关（true=全双工管线替代半双工 VoiceDetector）
    PERCEPTION_VOICE_VAD_THRESHOLD: float = 0.5         # Silero VAD 语音概率阈值 (0-1)
    PERCEPTION_VOICE_SILENCE_DURATION: float = 0.8      # 静音多少秒后结束语句、触发最终转写（兼顾中文换气停顿与低延迟）

    # ── 声纹识别（Speaker Identification） ──────────────────────
    VOICEPRINT_ENABLED: bool = False                    # 声纹识别总开关
    VOICEPRINT_THRESHOLD: float = 0.75                  # 声纹匹配阈值 (0-1)，越高越严格
    VOICEPRINT_DATA_DIR: str = "data/speaker_profiles"  # 说话人档案存储目录
    VOICEPRINT_AUTO_REGISTER: bool = False              # 自动注册未知说话人（前端可覆盖）

    # ── 思考辅助（可自由开关）────────────────────────────────
    MENTAL_ACTIVITY_ENABLED: bool = False                # 心理活动：良知系统内心独白（生成+推送）

    # ── 心理活动专用模型（留空时回退小模型/expert 档）──
    MENTAL_MODEL_API_KEY: str = ""
    MENTAL_MODEL_API_URL: str = ""
    MENTAL_MODEL_NAME: str = ""
    MENTAL_MODEL_API_FORMAT: str = ""
    MENTAL_MODEL_PROVIDER: str = ""
    MENTAL_MODEL_OPENROUTER_SUPPLIER: str = ""
    MENTAL_MODEL_MAX_TOKENS: int = 1500
    MENTAL_MODEL_TEMPERATURE: float = 0.7
    MENTAL_MODEL_TIMEOUT: int = 60

    MEMORY_SUMMARY_ENABLED: bool = True                  # 记忆提炼总开关：按 owner 累计消息数达阈值后由 EventReducer 提炼事件记忆
    # 结构化历史里给 assistant 消息带 name=发言者身份名（OpenAI 兼容），让模型区分多 agent 谁说的是什么。
    # 仅对 openai 格式生效；若某个兼容端点不接受 assistant.name，可关掉回退到纯文本 [sender] 前缀。
    LLM_ASSISTANT_NAME_ENABLED: bool = True
    # 记忆提炼：某 owner 累计多少条新消息才触发一次总结（按 identity_name 分组，只总结该 owner）。
    MEMORY_EXTRACT_THRESHOLD: int = 30   # 前端可配置，范围 5~500

    # ── 记忆提取模型（独立于主聊天模型，避免主模型额度/供应商波动影响记忆写入）──
    # 留空时由 EventReducer 回退到调用方传入的主模型。
    MEMORY_MODEL_API_KEY: str = ""
    MEMORY_MODEL_API_URL: str = ""
    MEMORY_MODEL_NAME: str = ""
    MEMORY_MODEL_API_FORMAT: str = ""
    MEMORY_MODEL_PROVIDER: str = ""
    MEMORY_MODEL_OPENROUTER_SUPPLIER: str = ""
    MEMORY_MODEL_MAX_TOKENS: int = 8192
    MEMORY_MODEL_TIMEOUT: int = 180
    SKILLS_ENABLED: bool = True                          # 技能系统总开关（关闭后模型不加载/不激活任何技能）

    # ── 语音输出（TTS） ──────────────────────────────────────
    OUTPUT_TTS_ENABLED: bool = True                      # TTS 输出总开关（文本转语音）
    OUTPUT_TTS_LANGUAGE: str = "zh"                      # TTS 合成语言
    OUTPUT_TTS_OUTPUT_DIR: str = "data/output"           # TTS 音频输出目录
    OUTPUT_TTS_BACKEND: str = "local"                    # local=本地(edge-tts/Kokoro/Piper/say) / api=云端 API（OpenAI 兼容 /audio/speech）
    OUTPUT_TTS_API_KEY: str = ""                         # 云端 TTS API Key
    OUTPUT_TTS_API_URL: str = ""                         # 云端 TTS 地址（留空用 https://api.openai.com/v1/audio/speech）
    OUTPUT_TTS_API_MODEL: str = ""                       # 云端 TTS 模型名（留空用 tts-1）
    OUTPUT_TTS_API_VOICE: str = ""                       # 云端 TTS 音色（留空用 alloy）

    # 桌宠本地 TTS 引擎与音色：
    # - PET_TTS_ENGINE: auto（Apple Silicon 默认优先 Qwen3-TTS MLX → Kokoro → Piper → say）/ qwen3 / kokoro / piper / say
    # - PET_TTS_VOICE: Kokoro 回退音色（female=晓艺 zf_xiaoyi / male=云析 zm_yunxi 或 voice id）
    PET_TTS_ENGINE: str = "auto"
    PET_TTS_QWEN_MODEL: str = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit"
    PET_TTS_QWEN_SPEAKER: str = "Vivian"
    PET_TTS_QWEN_INSTRUCT: str = ""
    PET_TTS_VOICE: str = "female"

    # ── 空间增强 ──
    SPATIAL_ENHANCEMENT_ENABLED: bool = False          # 空间增强：心理活动输出当前空间位置/动作序列

    # ── 因果系统配置 ──
    CAUSAL_MIN_COOCCUR: int = 2             # 共现统计最小阈值
    CAUSAL_HOT_CACHE_TTL: int = 300         # 热缓存 TTL（秒）
    CAUSAL_CONFIDENCE_BOOST_DELTA: float = 0.05  # 每次回忆边置信度增量
    CAUSAL_CONFIDENCE_MAX: float = 0.99     # 最大置信度上限
    CAUSAL_MIN_ANCHOR_CONFIDENCE: float = 0.50  # 锚点置信度下限：低于此值视为无关查询，深度回忆回退
    #   （语义纯匹配实测：真实≥0.53，闲聊噪声≤0.37，0.50 可干净分离）
    CAUSAL_MIN_EVENT_RELEVANCE: float = 0.35   # 佐证事件最低因果关联度：低于此值不入佐证、不挂链

    # ── 视频识别（ffmpeg 分段采样 → 图片视觉模型逐段识别 → 时间轴聚合）──
    # 用户在聊天框直接传视频时，后端自动抽帳并复用已配置的图片视觉模型，前端无需改。
    # 前提：系统可用 ffmpeg/ffprobe（PATH 或配置 VIDEO_FFMPEG_PATH）；图片识别模型已配置（VISION_*）。
    VIDEO_ANALYSIS_ENABLED: bool = True
    VIDEO_SEGMENT_SECONDS: int = 30      # 每段时长（秒）：采样帧按此归组分段
    VIDEO_FRAMES_PER_SEGMENT: int = 4    # 每段采样帧数（= 段内均匀采样率）：4 帧约 2x2 拼图一笔视觉调用
    VIDEO_MAX_DURATION_SECONDS: int = 600  # 单视频最长处理时长（秒），超出部分截断
    VIDEO_MAX_SIZE_MB: int = 50          # 单视频最大体积（WS 附件并行限制）
    VIDEO_MAX_TOTAL_FRAMES: int = 60     # 单视频总帧数上限（成本保护：60 帧 ≈ 15 次视觉调用）
    VIDEO_FRAME_WIDTH: int = 768         # 抽帳缩放宽度（等比缩，高度自动）
    VIDEO_JPEG_QUALITY: int = 3          # 抽帳质量（-q:v，1最好~5最省）
    VIDEO_DESC_MAX_CHARS: int = 4000     # 注入对话上下文的最大描述长度
    VIDEO_FFMPEG_PATH: str = ""         # ffmpeg 所在目录（如 /opt/homebrew/bin）；留空=自动探测

    model_config = SettingsConfigDict(
        env_file=str(Path(__file__).resolve().parents[1] / ".env"),
        case_sensitive=False,
        extra="ignore",
    )

    _USER_CONFIG_PATH = Path.home() / ".cortex" / "settings.json"
    _USER_CONFIG_TEMPLATE = {
        "_comment": "Cortex 用户级配置，覆盖 .env 中的同名项。删除此项可恢复 .env 配置。",
        "LARGE_MODEL_API_KEY": "",
        "LARGE_MODEL_API_URL": "",
        "LARGE_MODEL_NAME": "",
        "LARGE_MODEL_PROVIDER": "",
        "LARGE_MODEL_CONTEXT_LENGTH": 0,
        "MEDIUM_MODEL_API_KEY": "",
        "MEDIUM_MODEL_API_URL": "",
        "MEDIUM_MODEL_NAME": "",
        "MEDIUM_MODEL_PROVIDER": "",
        "MEDIUM_MODEL_CONTEXT_LENGTH": 0,
        "SMALL_MODEL_API_KEY": "",
        "SMALL_MODEL_API_URL": "",
        "SMALL_MODEL_NAME": "",
        "SMALL_MODEL_PROVIDER": "",
        "SMALL_MODEL_CONTEXT_LENGTH": 0,
        "LARGE_MODEL_OPENROUTER_SUPPLIER": "",
        "MEDIUM_MODEL_OPENROUTER_SUPPLIER": "",
        "SMALL_MODEL_OPENROUTER_SUPPLIER": "",
    }

# @link:block FnConfigSettingsEnsureUserConfig_f8a1a1 = Structure
    def _ensure_user_config(self) -> None:
        """确保 ~/.cortex/settings.json 存在，不存在则自动创建模板"""
        import json
        cortex_dir = self._USER_CONFIG_PATH.parent
        if not cortex_dir.exists():
            cortex_dir.mkdir(parents=True, exist_ok=True)
            logger.info("已创建用户配置目录: %s", cortex_dir)
        if not self._USER_CONFIG_PATH.exists():
            self._USER_CONFIG_PATH.write_text(
                json.dumps(self._USER_CONFIG_TEMPLATE, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            logger.info("已创建用户配置模板: %s", self._USER_CONFIG_PATH)
            logger.info("可编辑此文件覆盖 .env 中的模型配置")

# @link:block FnConfigSettingsModelPostInit_6b44ba = Structure
    def model_post_init(self, __context) -> None:
        """创建必要的数据目录，并加载用户级配置覆盖"""
        db_dir = os.path.dirname(self.SQLITE_PATH)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

        self._ensure_user_config()
        self._load_user_config()
        self._apply_current_memory_lib()

# @link:block FnConfigSettingsApplyCurrentMemoryLib_47a03a = Structure
    def _apply_current_memory_lib(self) -> None:
        """启动时应用 memory_libs.json 的 current 库到运行时路径。

        否则后端重启后 EventStore 会回落默认库（data/memory.db），
        即使上次已切换到其他记忆库 —— 导致"切换的库读不到/读错库"。
        backend（纯对话）的记忆路径通过委托本 settings 实时读取，无需单独同步。
        """
        try:
            data = self.get_memory_libs()
            lib = data.get("libs", {}).get(data.get("current", ""))
            if not lib:
                return
            object.__setattr__(self, "MEMORY_DB_PATH", lib["db"])
            object.__setattr__(self, "MEMORY_FAISS_INDEX", lib["faiss"])
            object.__setattr__(self, "MEMORY_ID_MAP", lib["id_map"])
            # 因果图跟记忆库走：启动时应用当前库的因果图路径（旧库无 causal 字段则派生）
            object.__setattr__(
                self, "CAUSAL_DB_PATH",
                lib.get("causal") or self._causal_db_path_for(
                    data.get("current", "默认"), str(Path(self.MEMORY_DB_PATH).parent)),
            )
        except Exception as e:
            # 失败会让所有记忆读写继续走旧/默认路径，调用方却以为已切换
            logger.warning(f"[_apply_current_memory_lib] 应用记忆库失败，沿用旧路径: {e}", exc_info=True)

# @link:block FnConfigSettingsLoadUserConfig_3963a3 = Structure
    def _load_user_config(self):
        """加载 ~/.cortex/settings.json，覆盖 .env 中的同名配置

        优先级: 用户 settings.json > 项目 .env > 硬编码默认值
        只覆盖 Settings 类中已定义的字段，忽略 JSON 中的未知 key。
        """
        if not self._USER_CONFIG_PATH.exists():
            return

        try:
            import json
            user_config = json.loads(self._USER_CONFIG_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("用户配置文件解析失败 (%s): %s", self._USER_CONFIG_PATH, e)
            return
        if not isinstance(user_config, dict):
            logger.warning("用户配置文件不是 JSON 对象，已忽略 (%s)", self._USER_CONFIG_PATH)
            return

        from infra.secret_store import resolve
        overridden = []
        for key, value in user_config.items():
            if key.startswith("_"):
                continue
            if hasattr(type(self), 'model_fields') and key in type(self).model_fields:
                setattr(self, key, resolve(key, value))
                overridden.append(key)

        if overridden:
            logger.info("已应用用户配置 (%s): %s", self._USER_CONFIG_PATH, ", ".join(overridden))

    # @link:block Settings_SaveUserConfig = Guard
    def save_user_config(self, keys: Optional[list] = None, values: Optional[dict] = None) -> None:
        """将可持久化配置（含自定义人设/系统提示词覆盖）写回 ~/.cortex/settings.json。

        Args:
            keys: 要保存的 key 列表；None 时保存人设相关 key（PERSONA_PROMPTS / SYSTEM_PROMPT_OVERRIDES）
            values: 待落盘的新值（key → value）；缺省时读取当前内存值。
                API 更新配置时先落盘再应用，写失败不会让内存/环境变量领先于文件（见 §102）。

        Raises:
            RuntimeError: 文件存在但无法解析，或内容不是 JSON 对象（原文件保持不动）
            OSError: 写入/替换失败
        """
        import json
        import sys
        try:
            if keys is None:
                keys = ["PERSONA_PROMPTS", "SYSTEM_PROMPT_OVERRIDES"]
            path = self._USER_CONFIG_PATH
            with _SETTINGS_JSON_LOCK:
                # 跨进程文件锁（见 docs/ERRORS_AND_FIXES.md §96）：settings.json 也可能被
                # 前端子进程启动的后端并发写。导入失败时降级为仅线程锁。
                import contextlib
                try:
                    from utils.faiss_lock import faiss_file_lock
                    _file_lock: "contextlib.AbstractContextManager[object]" = faiss_file_lock(str(path))
                except Exception as _lock_err:
                    logger.debug(f"[save_user_config] faiss_file_lock 不可用，降级为仅线程锁: {_lock_err}")
                    _file_lock = contextlib.nullcontext()
                with _file_lock:
                    data = {}
                    if path.exists():
                        try:
                            data = json.loads(path.read_text(encoding="utf-8"))
                        except Exception as _read_err:
                            # 读不懂就不能写：旧实现静默当作 {} 再写回，会把文件里其它
                            # 已持久化的 key（模型参数/API Key 等）全部抹掉
                            # （见 docs/ERRORS_AND_FIXES.md §102）。保留原文件并向上报错。
                            raise RuntimeError(
                                f"settings.json 存在但无法解析，已中止保存以免覆盖其它配置: {path}"
                            ) from _read_err
                        if not isinstance(data, dict):
                            raise RuntimeError(
                                f"settings.json 内容不是 JSON 对象，已中止保存以免覆盖其它配置: {path}"
                            )
                    from infra.secret_store import stage
                    updates = {
                        key: values[key] if values is not None and key in values else getattr(self, key)
                        for key in keys if key in type(self).model_fields
                    }
                    with stage(updates, data) as persisted:
                        data.update(persisted)
                        # 原子写：先写 0o600 临时文件再替换，防读端读到半写或明文密钥权限过宽，失败清理 .tmp
                        import os as _os
                        path.parent.mkdir(parents=True, exist_ok=True)
                        tmp = path.with_suffix(".tmp")
                        try:
                            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                            try:
                                _os.chmod(tmp, 0o600)
                            except OSError as _exc:
                                logger.debug("[save_user_config] 忽略 OSError: %s", _exc)
                            _os.replace(tmp, path)
                        except (OSError, ValueError, TypeError, KeyError):
                            try:
                                if tmp.exists():
                                    tmp.unlink()
                            except OSError as _exc:
                                logger.debug("[save_user_config] 忽略 OSError: %s", _exc)
                            raise
        except Exception as e:
            logger.error("用户配置保存失败: %s", e)
            raise

    # ------------------------------------------------------------------
    # 记忆库管理（多记忆库切换 + 命名）
    # 配置存 ~/.cortex/memory_libs.json：
    #   {"current": "默认", "libs": {"默认": {"db": "...", "faiss": "...", "id_map": "..."}, ...}}
    # ------------------------------------------------------------------

# @link:block FnConfigSettingsMemoryLibsPath_64401e = Structure
    @property
    def _memory_libs_path(self):
        return Path.home() / ".cortex" / "memory_libs.json"

# @link:block FnConfigSettingsCausalDbPathFor_97e4d0 = Structure
    @staticmethod
    def _causal_db_path_for(name: str, base_dir: str) -> str:
        """派生某记忆库对应的因果图路径（data/causal_{safe}.db），与事件库同目录"""
        import re
        safe = re.sub(r'[^0-9A-Za-z_\-\u4e00-\u9fff]', '', name) or "lib"
        return str(Path(base_dir) / f"causal_{safe}.db")

# @link:block FnConfigSettingsGetMemoryLibs_dced43 = Structure
    def get_memory_libs(self) -> dict:
        """读取记忆库配置；无配置/读取失败时返回默认记忆库（当前 settings 的路径）。

        并发写（切换记忆库）可能读到半写内容 → JSON 解析失败 → 重试一次。
        """
        import json
        import time
        for _ in range(2):
            try:
                if self._memory_libs_path.exists():
                    data = json.loads(self._memory_libs_path.read_text(encoding="utf-8"))
                    if data.get("libs"):
                        return data
                # 无配置或 libs 为空 → 返回默认库（不必重试）
                break
            except (OSError, ValueError, TypeError, KeyError) as e:
                # 读到半写/损坏内容 → 稍等后重试一次；最终回退默认库必须可诊断
                logger.warning(f"[get_memory_libs] 记忆库配置读取失败，重试中: {e}")
                time.sleep(0.05)
        return {
            "current": "默认",
            "libs": {
                "默认": {
                    "db": self.MEMORY_DB_PATH,
                    "faiss": self.MEMORY_FAISS_INDEX,
                    "id_map": self.MEMORY_ID_MAP,
                    "causal": str(Path(self.MEMORY_DB_PATH).parent / "causal.db"),
                }
            },
        }

# @link:block FnConfigSettingsSaveMemoryLibs_26e658 = Structure
    def _save_memory_libs(self, data: dict) -> None:
        import json
        import os
        path = self._memory_libs_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

# @link:block FnConfigSettingsResetMemorySingletons_652b97 = Structure
    def _reset_memory_singletons(self) -> None:
        """切换记忆库后重置事件记忆相关单例，使其按新路径重新加载"""
        try:
            import modules.memory.event_store as es_mod
            es_mod.EventStore._instance = None
        except ImportError as e:
            logger.warning(f"[_reset_memory_singletons] 重置记忆单例失败，该组件可能仍指向旧库: {e}", exc_info=True)
        try:
            import modules.memory.event_retrieval as er_mod
            er_mod.EventRetrieval._instance = None
            # 检索单例只剩这一份（get_event_retrieval() 与类访问器同一个对象），
            # 以前那套模块级 _retrieval_instance 已经并进来，不用再各重置一次
        except ImportError as e:
            logger.warning(f"[_reset_memory_singletons] 重置记忆单例失败，该组件可能仍指向旧库: {e}", exc_info=True)
        # Embedding 模型与记忆库无关（同一个模型），切库保留实例，避免反复重载模型
        # （旧 backend 时代因两套单例需重置；合并后唯一单例可复用）
        # 事件提取器缓存旧 EventStore，需一并重置
        try:
            import modules.memory.event_reducer as red_mod
            red_mod._reducer_instance = None
        except ImportError as e:
            logger.warning(f"[_reset_memory_singletons] 重置记忆单例失败，该组件可能仍指向旧库: {e}", exc_info=True)
        # 因果图跟记忆库走：切换库后重置 CausalGraph 单例，按新 CAUSAL_DB_PATH 重新加载
        try:
            import modules.memory.causal_graph as cg_mod
            cg_mod.CausalGraph._instance = None
        except ImportError as e:
            logger.warning(f"[_reset_memory_singletons] 重置记忆单例失败，该组件可能仍指向旧库: {e}", exc_info=True)

# @link:block FnConfigSettingsSwitchMemoryLib_57f78c = Structure
    def switch_memory_lib(self, name: str) -> bool:
        """切换到指定记忆库（更新运行时路径 + 重置记忆单例，原子化）

        因果图跟记忆库走：每个库有独立 causal.db（旧库无 causal 字段时按库名派生）。
        """
        with _MEMORY_SWITCH_LOCK:
            data = self.get_memory_libs()
            lib = data.get("libs", {}).get(name)
            if not lib:
                return False
            # 兼容旧库：无 causal 字段 → 派生并补写，保证因果图也隔离
            if not lib.get("causal"):
                lib["causal"] = self._causal_db_path_for(
                    name, str(Path(self.MEMORY_DB_PATH).parent))
                self._save_memory_libs(data)
            data["current"] = name
            self._save_memory_libs(data)
            object.__setattr__(self, "MEMORY_DB_PATH", lib["db"])
            object.__setattr__(self, "MEMORY_FAISS_INDEX", lib["faiss"])
            object.__setattr__(self, "MEMORY_ID_MAP", lib["id_map"])
            object.__setattr__(self, "CAUSAL_DB_PATH", lib["causal"])
            self._reset_memory_singletons()
        return True

# @link:block FnConfigSettingsCreateMemoryLib_cbaf3a = Structure
    def create_memory_lib(self, name: str) -> Optional[dict]:
        """创建并命名一个新记忆库（默认路径 data/memory_{safe}.*），并切换过去"""
        import re
        data = self.get_memory_libs()
        if name in data.get("libs", {}):
            return None
        base = str(Path(self.MEMORY_DB_PATH).parent)
        safe = re.sub(r'[^0-9A-Za-z_\-\u4e00-\u9fff]', '', name) or "lib"
        lib = {
            "db": str(Path(base) / f"memory_{safe}.db"),
            "faiss": str(Path(base) / f"events_faiss_{safe}.index"),
            "id_map": str(Path(base) / f"events_id_map_{safe}.json"),
            "causal": str(Path(base) / f"causal_{safe}.db"),
        }
        data.setdefault("libs", {})[name] = lib
        data["current"] = name
        self._save_memory_libs(data)
        self.switch_memory_lib(name)
        return lib

# @link:block FnConfigSettingsRenameMemoryLib_d296e7 = Structure
    def rename_memory_lib(self, old_name: str, new_name: str) -> bool:
        """重命名记忆库"""
        data = self.get_memory_libs()
        libs = data.get("libs", {})
        if old_name not in libs or new_name in libs:
            return False
        libs[new_name] = libs.pop(old_name)
        if data.get("current") == old_name:
            data["current"] = new_name
        self._save_memory_libs(data)
        return True

# @link:block FnConfigSettingsDeleteMemoryLib_65be5e = Structure
    def delete_memory_lib(self, name: str, physical: bool = False) -> bool:
        """删除记忆库注册项（默认停用物理删除，防止误删共享数据库或用户数据）。

        安全保护：
        - `physical=False` 为默认值，仅从 memory_libs.json 移除注册项，保留磁盘文件；
        - 即使显式传入 `physical=True`，也拒绝物理删除主聊天数据库（`SQLITE_PATH`）、
          知识库（`KNOWLEDGE_DB_PATH`）、Trace 库（`OBSERVABILITY_TRACE_DB_PATH`）
          以及任何当前正在使用的路径；若物理删除失败则返回 `False` 且不移除注册项。
        删除后的兜底保证至少有一个记忆库可用：
        - 删的是当前库 → 自动切到剩余库（优先"默认"，否则第一个）
        - 删到最后一个库 → 自动重新生成一个新的"默认"库
        """
        data = self.get_memory_libs()
        libs = data.get("libs", {})
        if name not in libs:
            return False
        lib_files = libs.get(name) or {}

        # 受保护的共享数据库路径（解析绝对真实路径，防默认库改名/符号链接后误删聊天库）
        protected_paths = set()
        for attr in ("SQLITE_PATH", "KNOWLEDGE_DB_PATH", "OBSERVABILITY_TRACE_DB_PATH"):
            raw = getattr(self, attr, "")
            if raw:
                try:
                    protected_paths.add(Path(raw).expanduser().resolve())
                except OSError:
                    protected_paths.add(Path(raw).expanduser().absolute())

        # 若显式要求物理删除，先校验是否触碰受保护路径或被其他注册库引用
        if physical and lib_files:
            other_paths = set()
            for other_name, other_lib in libs.items():
                if other_name == name or not isinstance(other_lib, dict):
                    continue
                for f in ("db", "faiss", "id_map", "causal"):
                    op = other_lib.get(f)
                    if op:
                        try:
                            other_paths.add(Path(op).expanduser().resolve())
                        except OSError:
                            other_paths.add(Path(op).expanduser().absolute())

            targets: list[Path] = []
            for f in ("db", "faiss", "id_map", "causal"):
                p = lib_files.get(f)
                if not p:
                    continue
                try:
                    resolved = Path(p).expanduser().resolve()
                except OSError:
                    resolved = Path(p).expanduser().absolute()
                if resolved in protected_paths:
                    logger.error(
                        "[memory_lib] 拒绝物理删除受保护数据库文件 (%s): %s", name, p
                    )
                    return False
                if resolved in other_paths:
                    logger.error(
                        "[memory_lib] 拒绝物理删除仍被其他记忆库引用的文件 (%s): %s", name, p
                    )
                    return False
                targets.append(resolved)

            for path in targets:
                if path.exists() and path.is_file():
                    try:
                        path.unlink()
                    except (OSError, RuntimeError, AttributeError, ValueError) as e:
                        logger.error("[memory_lib] 物理删除文件失败 %s: %s", path, e)
                        return False

        libs.pop(name, None)

        # 兜底：删到最后一个库 → 重新生成默认库
        if not libs:
            base = str(Path(self.MEMORY_DB_PATH).parent)
            libs["默认"] = {
                "db": str(Path(base) / "memory.db"),
                "faiss": str(Path(base) / "events_faiss.index"),
                "id_map": str(Path(base) / "events_id_map.json"),
                "causal": str(Path(base) / "causal.db"),
            }
            data["current"] = "默认"
        elif data.get("current") == name:
            # 删的是当前库 → 切到剩余库（优先默认，否则任意一个）
            if "默认" in libs:
                data["current"] = "默认"
            else:
                data["current"] = sorted(libs.keys())[0]
        self._save_memory_libs(data)
        self.switch_memory_lib(data["current"])
        return True

# @link:block FnConfigSettingsMemoryLibEventCount_0183f5 = Structure
    def memory_lib_event_count(self, name: str) -> int:
        """返回指定记忆库的事件数量（用于列表展示）"""
        import os
        lib = self.get_memory_libs().get("libs", {}).get(name)
        if not lib:
            return 0
        # DB 文件不存在（新建未用过）→ 直接返回 0，避免 sqlite3.connect 创建空 DB
        if not os.path.exists(lib["db"]):
            return 0
        try:
            import sqlite3
            conn = sqlite3.connect(lib["db"])
            try:
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM events")
                return cur.fetchone()[0]
            finally:
                conn.close()
        except Exception:
            return 0

# 全局配置实例
try:
    settings = Settings()
except Exception as e:  # pragma: no cover — 兜底路径：仅在 Settings() 构造失败时触发；
    # 而任何导致首次构造失败的环境（非法 env/缺失 .cortex）下，Settings(_env_file=None)
    # 同样会失败，故该分支在真实环境不可达（构造成功场景不可构造）。
    logger.warning("Failed to load settings from .env: %s", e)
    logger.warning("Using default settings. Create a .env file for production.")
    settings = Settings(_env_file=None)
