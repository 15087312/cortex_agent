# 领域示例工作流

面向真实生活决策的工作流示例。设计原则是**不让模型空谈**：每个工作流都先用
`code` 节点做一次客观量化，把主观问题变成可比较的数字，再让模型基于这些数字
做判断。这样输出才有证据链，也才能在样本不足时诚实地说「不可靠」。

## 示例清单

### 1. 情感分析（大学生版）— `college_emotion_analysis.yaml`

把一段聊天记录拆成「事实 → 情绪 → 需求 → 回复建议」。

- **量化**：消息条数、双方字数比、问句数、冷场词/暖场词密度
- **分析**：区分事实 / 你对事实的解读 / 对方可能的心理，每条结论标注依据
- **产出**：三档回复草稿（稳妥 / 试探 / 直接），可直接复制发送

输入：
| 变量 | 必填 | 说明 |
|---|---|---|
| `chat_log` | ✅ | 对话原文，建议每行一条，带「我:」「TA:」前缀 |
| `relation_stage` | | 初识 / 暧昧期 / 恋爱中 / 冷战 / 分手后 |
| `my_goal` | | 你这次想达成什么 |

### 2. 舆情分析（事件版）— `public_opinion_analysis.yaml`

输入一个事件和一批素材（评论、帖子、报道摘录），输出舆论结构与应对建议。

- **量化**：正/负/中立词命中、情绪基调、极化程度、事实性要素占比、煽动性表达
- **分析**：把素材分成【事实】【观点】【情绪】【疑似带节奏】四类，识别争议焦点与阵营话术
- **产出**：阶段判断、3-7 天走向预判、该做与不该做的事、升级预警信号
- **可选实时抓取**：填 `live_topic` 会抓取中新网滚动新闻标题补充素材；
  抓不到或留空都能正常工作，此时只用你提供的素材

输入：
| 变量 | 必填 | 说明 |
|---|---|---|
| `topic` | ✅ | 事件/话题名称 |
| `materials` | ✅ | 素材正文，一行一条，可带来源标注 |
| `live_topic` | | 可选关键词，触发实时新闻抓取 |
| `my_position` | | 当事方 / 竞品 / 投资者 / 媒体 / 网友 / 旁观者 |
| `concern` | | 你最关心的问题 |

## 运行

### 用 API

```bash
curl -X POST http://127.0.0.1:9000/api/workflows/college_emotion_analysis/run \
  -H 'Content-Type: application/json' \
  -d '{"variables": {"chat_log": "我: 在吗\nTA: 在忙", "relation_stage": "暧昧期"}}'
```

### 用 ai_backend 的 AI 工具

模型会自动调用这几个工具：
`cortexflow_list_workflows` → `cortexflow_get_workflow` → `cortexflow_run`。
可以直接说「用情感分析跑一下这段聊天记录」。

### 在 Web 界面

打开 `http://127.0.0.1:9000/`，在「工作台」里可以看到并运行这两个工作流。

## 需要模型

这两个工作流依赖 LLM，启动服务时需要提供 key（本例用 DeepSeek）：

```bash
OPENAI_API_KEY=<your-key> \
OPENAI_BASE_URL=https://api.deepseek.com/v1 \
python run.py
```

## 实现要点（改的时候注意）

1. **`code` 节点禁止 `import`**：`re` / `json` / `math` / `datetime` 已注入，
   直接用即可。
2. **`code` 节点白名单里没有 `Exception`**：不能写 `try/except`，请用「先判空再处理」
   的方式保证降级安全。
3. **`entry` 必须是真正的第一个节点**：如果 `entry` 指向中间节点，前面的节点
   会被判定为 Unreachable 而校验失败。
4. **分支的两条路都要能「汇合」到同一变量**：例如舆情工作流里，不抓取时也要
   经过 `merge_news`，否则 `${merged.materials}` 会是空值。
5. **`text` 节点的拼接用 `text_action: concat`**，参数是 `items` + `separator`；
   `join` 是另一个语义（对单个 list 分隔拼接）。
6. **tier 名不要和 identity 混淆**：tier 决定实际模型，identity 只是角色名。

## 已知的引擎修复

构建这两个示例时发现并修掉了两个会互相掩盖的 bug（见
`src/cortexflow/adapters/model_runtime.py` 与 `tests/test_model_tier_cache.py`）：

- **模型名回退错位**：tier 未命中缓存时会把 `identity`（角色名，如 `writer`）
  当成模型名发给 API，报 `you passed writer` 这类难以定位的 400。
- **tier 缓存并发竞争**：`set_tier_cache` 原本整体替换缓存，而适配器是进程级
  单例，两个工作流并发运行时互相清空对方的 tier，导致间歇性失败。
