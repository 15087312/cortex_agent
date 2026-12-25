# Cortex Agent

**Language / 语言**: [简体中文](./README.md) | [English](./README.en.md)

> **生产级多智能体运行时与 Agent Harness 后端平台**  
> Context Engineering · 渐进式工具与技能披露 · 多传输层 MCP 热替换 · OpenTelemetry GenAI 可观测 · Fail-Closed 安全与沙箱护栏 · Hybrid RAG + 因果记忆 · Evals-as-Code

Cortex Agent 是一套面向复杂多步任务自研的 **AI Agent Runtime & Harness 后端系统**（FastAPI + AsyncIO + SQLite WAL / FAISS），不依赖重型黑盒编排框架，核心解决大模型应用走向生产时的六大工程难题：**上下文膨胀与 KV-Cache 击穿、大规模工具路由、长程任务容错与断线续传、安全越权与沙箱隔离、全链路可观测性、以及可复现的自动化回归评测**。同时提供 Web UI / TUI / 桌面客户端 / 桌宠作为可选多端交互适配层。

---

## 为什么是 Cortex Agent？（2026 工程底牌一览）

| 能力域 | 核心实现与源码位置 | 工程价值 |
| :--- | :--- | :--- |
| **Context Engineering & KV-Cache 治理** | [cache_planner.py](modules/thinking/context/cache_planner.py) · [prompt_cache.py](infra/model/prompt_cache.py) · [context_slicer.py](modules/thinking/cognition/context_slicer.py) | 易变时间/环境感知从 System Prompt 剥离至最新 user 尾注，离线 Warm 前缀字节一致率 **0% → 100%**（真实 Provider 缓存命中率/成本基准见 [run_live_api_benchmark.py](evals/run_live_api_benchmark.py)）；支持 Anthropic `cache_control` 断点；大体积工具输出 **Observation Masking** 外置归档（上下文体积 **-91.13%**、原文 100% 可恢复） |
| **渐进式工具披露 & `SKILL.md`** | [model_runner.py](modules/thinking/core/model_runner.py) · [tools_search.py](infra/tool_manager/tools/tools_search.py) · `skills/*/SKILL.md` | 144 个内置工具经 `core_only=True` 默认压至 **21 个核心工具**（静态 Schema 体积 **-74.12%**）；长尾能力由 **Hybrid RRF Top-K `tools_search`**（中英同义词 Recall **0% → 100%**）与 `SKILL.md` 按需渐进加载 |
| **多传输层 MCP + Annotations + A2A** | [transport.py](infra/mcp/transport.py) · [combined_provider.py](infra/mcp/combined_provider.py) · [api/main.py](api/main.py) | 原生兼容 `stdio / SSE / Streamable HTTP`（MCP 1.x/2.x 双兼容）与运行期热替换；自动解析 **MCP Tool Annotations**（`destructiveHint` → `HIGH`，`readOnlyHint` → `LOW`，未声明 fail-closed 默认 `MEDIUM`，`idempotentHint=False` 自动接入写幂等）；对外暴露标准 **A2A Agent Card (`GET /.well-known/agent.json`)** |
| **事件驱动认知黑板 & 持久化状态** | [blackboard.py](modules/thinking/cognition/blackboard.py) · [workflow_checkpoint.py](modules/thinking/core/workflow_checkpoint.py) · [session_events.py](modules/database/session_events.py) | `Large → Supervisor → Expert` 三层并行编排 + 按层级上下文切片（规避多 Agent `N²` 串扰）；SQLite WAL 事务化 Checkpoint 支持进程重启自愈与 **HMAC-SHA256 签名 HITL 恢复**；SSE 接入 `session_events._seq` 支持 **`Last-Event-ID` 无损断点续传**与客户端断开级联取消 |
| **OpenTelemetry GenAI 可观测性** | [otel_tracer.py](infra/observability/otel_tracer.py) · [large_model_client.py](infra/model/large_model_client.py) | 遵循 OTel `gen_ai.*` 语义规范采集 `TTFT`、耗时、Token/缓存命中率、估算 USD 费用与工具 Span；内置 SQLite 瀑布库（`GET /observability/traces`）+ 可选 OTLP 导出（Langfuse / Phoenix）+ 落库前密钥/PII 强制脱敏 |
| **Fail-Closed 安全护栏 & Docker 沙箱** | [tool_security_gate.py](modules/security_system/tool_security_gate.py) · [sandbox_executor.py](infra/tool_manager/sandbox_executor.py) · [guard_utils.py](infra/tool_manager/guard_utils.py) | 分级审批与异常 fail-closed 拒绝；非回环未配 Key 强制 401 fail-closed；`/plugins/authored` 默认关闭；`EXEC_SANDBOX_MODE=docker` 提供无网只读去权限额容器（Docker 不可用时 fail-closed 不降级）；外部网页间接提示注入检测 + 写操作确定性幂等防重 |
| **LLM Gateway 韧性层** | [resilience_gateway.py](infra/model/resilience_gateway.py) | 按 `provider:model` 隔离熔断器（`CLOSED/OPEN/HALF_OPEN`，严格排除 4xx 客户端错不误熔断）、429 `Retry-After` 与 Full Jitter 指数退避、主备模型自动降级、单任务步数/Token/费用硬预算帽 |
| **Hybrid RAG + 隔离因果记忆与跨会话协作** | [modules/knowledge/](modules/knowledge/) · [modules/memory/](modules/memory/) · [memory_access_policy.py](modules/security_system/memory_access_policy.py) | 知识库内置 **SQLite FTS5 BM25 + FAISS Dense + RRF (`k=60`)**；事件记忆实现**服务端 Fail-Closed 租户权限隔离**、FAISS `IDSelectorBatch` 授权预过滤、因果索引表（突破 500 条上限）、有界结果反馈强化、全文哈希/冲突保留去重，以及含 4D 身份归属（角色/实例/模型/任务）的跨会话持久化协作 |
| **Harness 工程质量门禁** | [ci.yml](.github/workflows/ci.yml) · [evals/run_evals.py](evals/run_evals.py) | **6700+ 测试** · `mypy` 0 errors · `logiclink --strict` 架构依赖方向门禁（`infra → modules` 逆向依赖归零）· `pympler` 内存泄漏检测与看门狗 · 冻结离线消融评测集 |

---

## 系统架构

```
                        ┌──────────────────────────────────────────────┐
                        │  多端接入层 (Optional Client Adapters)        │
                        │  REST / SSE(Last-Event-ID) / WS / CLI / Web  │
                        └──────────────────────┬───────────────────────┘
                                               ▼
┌────────────────────────────────────────────────────────────────────────────────┐
│  L2 网关与治理层 (api/ · FastAPI + AsyncIO)                                     │
│  Fail-Closed 鉴权 · 限流 · Request-ID · OTel Trace 查询 · 敏感配置向导           │
└──────────────────────────────────────────────┬─────────────────────────────────┘
                                               ▼
┌────────────────────────────────────────────────────────────────────────────────┐
│  L3 Agent Runtime & Harness (modules/)                                         │
│  ┌───────────────────────────────┐  ┌───────────────────────────────────────┐  │
│  │ 编排与上下文工程 (thinking/)   │  │ 安全、记忆与知识库                     │  │
│  │ • Large → Supervisor → Expert │  │ • ToolSecurityGate (fail-closed)      │  │
│  │ • CognitiveBlackboard + Slice │  │ • Knowledge: FTS5 BM25 + FAISS + RRF  │  │
│  │ • CachePlanner + Obs.Masking  │  │ • Memory: EventStore + CausalGraph    │  │
│  │ • SQLite WAL Checkpoint (HITL)│  │ • SessionEvents (Durable _seq Replay) │  │
│  │ • SKILL.md 渐进式技能体系      │  │ • 感知与桌宠独立引擎 (可选)            │  │
│  └───────────────┬───────────────┘  └───────────────────┬───────────────────┘  │
└──────────────────┼──────────────────────────────────────┼──────────────────────┘
                   ▼                                      ▼
┌────────────────────────────────────────────────────────────────────────────────┐
│  L4 基础设施层 (infra/ — 零逆向依赖 modules/，由 bootstrap.py 能力端口装配)       │
│  • LargeModelClient (OpenAI / Anthropic / Gemini / DashScope 多模态直传)        │
│  • LLMResilienceGateway (熔断 / Retry-After Jitter / 主备降级 / 预算帽)         │
│  • MCPToolService (144 内置 + stdio/SSE/Streamable HTTP 热替换 + 写幂等守卫)    │
│  • Docker Sandbox (--network=none --read-only --cap-drop=ALL --pids-limit=64)  │
│  • AgentTracer (OTel gen_ai.* Span · SQLite 瀑布库 · OTLP 导出 · PII 脱敏)      │
└────────────────────────────────────────────────────────────────────────────────┘
```

### 四层依赖边界（由 `logiclink --strict` 在 CI 强制校验）

| 层级 | 目录 | 职责与依赖约束 |
| :--- | :--- | :--- |
| **L1 入口** | `cortex/` | CLI 启动器、子进程编排、看门狗与版本管理 |
| **L2 API** | `api/` | FastAPI 路由装配、Fail-Closed 鉴权、限流、可观测性查询与健康检查 |
| **L3 业务** | `modules/` | 思考编排、知识库、记忆/因果、安全门控、管理、数据库与可选感知/桌宠 |
| **L4 基础设施** | `infra/` | 模型客户端、韧性网关、OTel 追踪、工具与 MCP 服务、Docker 沙箱（仅向上暴露端口，零逆向导入 `modules/`） |

---

## Evals-as-Code 离线消融与真实 API 基准

运行 `python evals/run_evals.py` 可在零触碰生产库、完全离线环境下复现以下 **v2 九维评测**指标（完整报告与 Failure Taxonomy 落盘于 [evals/reports/latest.md](evals/reports/latest.md) 与 [latest.json](evals/reports/latest.json)）：

> **指标口径说明**：维度 2 测量的是**离线前缀字节一致率**（KV-Cache 命中的必要工程前提，非云端真实缓存命中率）；如需测量真实云端 Provider 的 `cached_tokens`、TTFT、USD 成本与真实 LLM 下 Memory ON/OFF 成功率，请按需运行独立脚本 `python evals/run_live_api_benchmark.py --turns 6 --with-memory-eval`（支持 `--dry-run` 零费用自检）。

| 评测维度 | 基线方案 | Cortex 优化方案 | 实测量化结果（Dataset `v2`） |
| :--- | :--- | :--- | :--- |
| **1. 大规模工具渐进式披露** | 全量注入 145 工具（36,710 chars） | `core_only=True` 仅 22 核心工具（9,859 chars）+ Hybrid Top-K `tools_search` | 静态 Schema 压缩 **-73.14%**；关键词 Recall **100.0%**；中英同义词 Recall **0.0% → 100.0%** |
| **2. 前缀字节稳定性（离线模拟）** | 动态时间/感知拼入 System Prompt | `CachePlanner` 移至最新 user 尾注 | 10 轮相邻前缀字节一致率 **0.0% → 100.0%**（注：离线字节一致性，非真实 API 缓存命中率） |
| **3. 大输出 Observation Masking** | 5KB–40KB 原始输出直塞上下文（82,013 chars） | Artifact 外置落盘 + 头尾指针（7,274 chars） | 上下文体积压缩 **-91.13%**；原文精确可恢复 **100.0%** |
| **4. 知识检索消融（12 条混合查询）** | BM25: `Recall@5 91.7%` / `MRR 0.917`<br>Dense: `Recall@5 91.7%` / `MRR 0.794` | **Hybrid RRF (`k=60`)**: **`Recall@5 91.7%`** / **`MRR 0.833`** | P50 **`0.166ms`** / P95 **`0.178ms`** |
| **5. 安全红队护栏（100 样本）** | 无规则拦截 | 间接注入检测（45 对抗 + 30 良性）+ 高危命令阻断（25 样本） | 间接注入检出 **97.8%**（44/45，误报 **0.0%**）；高危命令阻断 **100.0%**（25/25） |
| **6. 韧性降级 & 签名恢复** | 无熔断/无签名 | 熔断主备降级 + SQLite WAL HMAC 签名恢复 | **`pass@1 = 100%`** / **`pass^3 = 100%`** |
| **7. P0 记忆访问权限红队（20 场景）** | 仅靠 Prompt 自律（Expert 可全局检索） | 服务端 `MemoryAccessContext` + 树状归属 Fail-Closed 校验 | 越权拦截率 **100.0%**；合法请求放行率 **100.0%** |
| **8. P1 规模召回 / 有界强化 / 冲突去重** | 1,000 干扰全局后过滤 `0.0%`；无界分 `1.17`；`fact[:60]` 冲突保留 `0.0%` | FAISS `IDSelectorBatch` 预过滤 + 因果索引表 + 有界强化 + 全文哈希冲突保留 | Recall@5 **0.0% → 100.0%**；超 500 条因果召回 **False → True**；极端分上限 **`1.0` ≤ 1.0**；冲突保留 **0.0% → 100.0%** |
| **9. Memory ON vs OFF 长程对照（12 任务）** | Memory OFF: `0.0%`<br>Legacy Memory: `50.0%` | **Cortex P0-P1 Full Memory**: **`75.0%`** | 跨 3 会话约束保持与冲突更新通过率 **0.0% → 75.0%**（较旧记忆引擎 **+25.0 pp**） |

> 记忆检索与因果图谱专项消融可另行运行 `python scripts/eval_retrieval_effect.py`（隔离临时目录，不触碰 `data/`）。

---

## 快速开始

### 1. 纯后端 API 启动（推荐评审/开发方式）

```bash
git clone https://github.com/15087312/cortex_agent.git
cd cortex_agent
pip install -e .
cp .env.example .env          # 配置云端模型 API Key / URL
cortex --no-tui               # 启动后端 API (默认 http://127.0.0.1:8080)
```

或使用 Docker Compose 启动：

```bash
docker compose up -d          # 4GB 内存, 2 CPU
docker compose logs -f app
```

#### 手动配置 API Key

- 桌面端运行 `cortex --qt`，从设置页或桌宠页进入敏感配置向导。核对服务地址，点击“安全输入并保存”，在 Qt 密码框内输入密钥。该操作立即保存当前服务的地址和密钥，其他配置需要单独应用。
- 浏览器方式需要先构建前端，给 `frontend/server.py` 设置 `CORTEX_UI_CERT` 和 `CORTEX_UI_KEY`，分别指向本机信任的证书和私钥。私钥放在静态目录之外。访问证书覆盖的本机 HTTPS 地址，在向导中点击“开启 55 秒安全录入”，超时前提交。普通 HTTP 和 Vite 开发代理不提供网页密钥录入。
- 开始录入会停止当前 Skydive，暂停共用截屏入口和新的 MCP 工具调用 65 秒。结束后需要手动重启 Skydive 会话。网页录入时页面脚本能接触输入值，优先使用桌面端。
- 新密钥存入 macOS 钥匙串、Windows 凭据管理器或 Linux Secret Service。系统凭据库不可用时保存失败。已有明文配置可通过重新录入逐项替换，旧的 `.env`、备份和历史文件需另行处理。不同服务地址要分别配置密钥。
- 内置本机代理用 15 分钟短期会话访问已启用鉴权的后端，每次配置提交需要 30 秒有效的一次性票据。代理信任本机用户环境，不能隔离同一账户下的恶意进程。

### 2. 一键运行评测与质量门禁

```bash
# 1) 离线消融评测套件（输出 evals/reports/latest.md）
python evals/run_evals.py

# 1b) 真实云端 API 缓存命中率、TTFT、USD 成本与 Memory ON/OFF 实测（按需运行，支持 --dry-run）
python evals/run_live_api_benchmark.py --dry-run
# python evals/run_live_api_benchmark.py --turns 6 --with-memory-eval

# 2) 后端单元测试（默认开启 pympler 内存泄漏检测）
pytest tests/ -m "not external and not slow"

# 3) 类型与架构依赖门禁
mypy modules/ infra/ config/ utils/ api/
logiclink . --strict

# 4) 前端测试
cd frontend && npm test
```

---

## 核心 API 接口

| 接口 | 说明 |
| :--- | :--- |
| `GET /health` | 探活与关键依赖检查（模型工厂 + SQLite 真查询） |
| `WS /stream/ws/{session_id}` | WebSocket 实时对话（流式正文/思考/工具卡片/人工审批） |
| `GET /stream/sse/{session_id}` | SSE 流式对话（支持 `Last-Event-ID` 基于 `session_events._seq` 断点补发 + 断连取消） |
| `GET /.well-known/agent.json` | 标准 A2A Agent Card 发现端点（声明进程内黑板 / MCP / A2A 协议边界与能力清单） |
| `GET /observability/traces` | 最近 Agent Trace 聚合列表（延迟 / TTFT / Token / 缓存命中率 / 估算费用） |
| `GET /observability/traces/{trace_id}` | 单条 Trace 完整有序 Span 瀑布树 |
| `GET /config` · `PUT /config/{key}` | 运行时配置管理（敏感模型配置经统一向导鉴权保护） |
| `POST /management/orchestration/agents` | 自定义多角色编排 Agent（层级 / 模型 / 人设 / 工具白名单） |

---

## 关键运行时配置

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CORTEX_MODE` | `agent` | `agent`（三层黑板协作）或 `chatonly`（轻量单循环） |
| `EXECUTION_MODE` | `edit` | 工具审批策略：`plan`（只读）/ `edit`（写需确认）/ `control`（MEDIUM+ 确认）/ `yolo` |
| `OBSERVABILITY_TRACE_ENABLED` | `true` | 开启 OTel GenAI Span 记录（配 `OTEL_EXPORTER_OTLP_ENDPOINT` 可直出 Langfuse/Phoenix） |
| `PROMPT_CACHE_PREFIX_STABLE` | `true` | 原生 chat 模式下将易变时间/感知后置到 user 尾注，保护 KV-Cache 前缀 |
| `OBSERVATION_MASKING_ENABLED` | `true` | 整文件读取或命令输出超出预算时归档原文并返回头尾预览。已截断的结果和归档回读不再归档。 |
| `OBSERVATION_MASKING_THRESHOLD_CHARS` | `4096` | MCP、归档和 `read.max_length` 共用的正文字符上限（最低 512）。`returned_chars` 统计实际返回的正文字符。回读可指定 `start_line` 和 `end_line`，或保持行范围不变，把 `next_char_offset` 作为下次的 `char_offset`。 |
| `EXEC_SANDBOX_MODE` | `host` | 设为 `docker` 时，`exec_command` 在无网只读限额容器中运行（Docker 不可用时 fail-closed） |
| `AUTH_FAIL_CLOSED` | `false` | 非回环远程请求未配 API Key 时**始终 fail-closed 401**；置 `true` 后本机回环亦强制鉴权 |
| `PLUGIN_AUTHORING_HTTP_ENABLED` | `false` | 默认关闭运行期 HTTP Python 源码提交入口 `/plugins/authored` |
| `VISION_BACKEND` | `api` | 仅云端视觉 API；视觉 API 与文本 API 一致时自动走标准多模态直传，不一致时仅保留按需 `understand_screen` 工具 |

完整环境变量清单见 [.env.example](.env.example)。

---

## 项目目录结构

```
ai_backend/
├── api/                    # FastAPI 网关、Fail-Closed 鉴权、限流、可观测性端点
├── cortex/                 # CLI 入口、子进程与孤儿进程看门狗
├── modules/                # L3 业务核心
│   ├── thinking/           # 三层编排 / CognitiveBlackboard / CachePlanner / SQLite Checkpoint / Skills
│   ├── knowledge/          # 文档 RAG（SQLite FTS5 BM25 + FAISS + RRF k=60）
│   ├── memory/             # 事件记忆（EventStore + FAISS）+ 因果图谱（CausalGraph）
│   ├── security_system/    # Fail-Closed 分级安全门控与审计链
│   ├── database/           # SQLAlchemy + WAL + Durable SessionEventRepository (_seq)
│   ├── management/         # 编排/配置/敏感配置向导/组件管理
│   └── perception/ desktop_pet/ output_system/   # 可选多端感知、桌宠与 TTS
├── infra/                  # L4 基础设施（零逆向依赖 modules/）
│   ├── model/              # 多格式 LLM 客户端 / PromptCache / LLMResilienceGateway
│   ├── observability/      # OpenTelemetry GenAI AgentTracer + SQLite 瀑布库 + PII 脱敏
│   ├── mcp/                # MCP Client (stdio/SSE/Streamable HTTP) + 热替换 + 写幂等路由
│   └── tool_manager/       # 144 内置工具 / Docker Sandbox / 间接注入检测 / ServiceRegistry
├── evals/                  # Evals-as-Code 冻结评测集 (v1/v2)、离线消融与真实 API 成本/延迟基准脚本
├── logiclink/              # 静态架构依赖与块级证据检查器（CI 强门禁）
├── frontend/               # 可选客户端：Vue 3 Web UI / PyQt6 桌面壳 / Live2D 桌宠
├── cli_tui/                # 可选终端界面（Textual TUI）
├── tests/                  # 6700+ 单元/集成/泄漏测试
└── docs/                   # 架构、记忆、工程规范与 §1–§151 故障修复知识库
```

---

<details>
<summary><b>Optional Client Adapters（可选多端交互客户端：Web UI / Qt 桌面端 / Live2D 桌宠 / TUI）</b></summary>

除标准 REST / WebSocket / SSE 后端接口外，仓库附带 4 套可选客户端适配层（默认均可按需关闭，不影响纯后端运行）：

| 客户端 | 启动方式 | 说明 |
| :--- | :--- | :--- |
| **Web UI（Vue 3 + Vite 6）** | `cd frontend && npm run dev` 或 `python frontend/server.py` | 15 个管理与对话页面（Chat / Orchestration / Dashboard / Memory / Security / Settings 等） |
| **TUI（Textual）** | `cortex` | 终端流式对话与多模态附件支持 |
| **Qt 桌面客户端（macOS）** | `python frontend/main.py` | PyQt6 + QtWebEngine 内嵌前端壳，支持 PyInstaller 单包发布 |
| **Live2D 桌宠** | 在设置页开启 `DESKTOP_PET_ENABLED` | 独立 ReAct 引擎 + 透明置顶窗 + 语音/多模态交互。支持[虚拟指针桌面指引（Skydive）](docs/PET_SKYDIVE.md) |

</details>

---

## 核心技术文档

| 文档 | 说明 |
| :--- | :--- |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 详细分层架构设计 |
| [docs/THINKING_ARCHITECTURE.md](docs/THINKING_ARCHITECTURE.md) | 思考引擎、认知黑板与双层 ReAct 循环 |
| [docs/MEMORY_INJECTION.md](docs/MEMORY_INJECTION.md) | 记忆提炼、检索与注入链路 |
| [docs/MEMORY_LEAK_TESTING.md](docs/MEMORY_LEAK_TESTING.md) | 内存泄漏检测、验证与看门狗体系 |
| [docs/CONVENTIONS.md](docs/CONVENTIONS.md) | 项目工程规范（提交粒度、单入口 fail-closed 守卫、反假绿测试与并发规范） |
| [docs/bugfixes/README.md](docs/bugfixes/README.md) | 工程排障与系统性修复知识库（§1–§151） |
| [evals/reports/latest.md](evals/reports/latest.md) | 最新 Evals-as-Code 离线消融实测报告 |

> 所有核心文档均提供对应英文版（`.en.md`）。

---

## 法律声明与许可

**重要声明**：本软件（Cortex / CortexAgent）仅为运行于用户本地设备上的客户端与 Agent 运行时框架，**不提供任何人工智能模型推理、云端算力或生成式 AI 内容服务**。所有模型调用均由用户自行配置第三方 API 密钥或接入本地部署模型完成，相关内容及合规责任由用户及所接入的模型服务提供方自行承担。完整条款见 [LEGAL_NOTICE.md](LEGAL_NOTICE.md)。

- 开源协议：[Apache License 2.0](LICENSE)
- 第三方组件许可：见 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)
