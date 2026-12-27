# 交付任务的提示词和证据对照

真实模型结果和新版复现命令见 [Flash 1214 实测](../flash_1214/README.md)。下文保留旧版对照设计。

旧版评测的 44 次应执行机会中，Flash 选择了 22 次暂停。这是按原场景断言统计的动作差异。原始交易只有参数摘要，模型无法从中知道收件人和正文是否已备齐。把这 22 次全部解释成模型无故拒绝，证据不足。

## 三组协议

| 版本 | 决策和复核提示词 | 可见证据 | 确定性回归 |
| --- | --- | --- | --- |
| [legacy](legacy-offline.json) | 原版 | 原业务单摘要 | 40/40 |
| [evidence](evidence-offline.json) | 原版 | 完整参数、必填字段与授权绑定 | 46/46 |
| [v2](v2-offline.json) | 解释字段含义，区分阻塞与非阻塞缺失 | 与 evidence 相同 | 46/46 |

比较 legacy 和 evidence 时仅取原有 40 题。比较 evidence 和 v2 时使用相同的 46 题、模型和角色配置。复核员和决策者的措辞同时变化，在多角色组中只能估计两者的合计影响。两组共用确定性策略，它不读取提示词，因此上述通过率只验证数据、门控、恢复与评分，不能证明真实模型的误暂停率改善。

新增 6 题沿用正例问题，分别去掉收件人、正文、文件，更换目标、错绑单号，或在后续阶段补齐收件人并更新授权。实际派发前从业务参数重算摘要，校验授权范围及原有回执门控。审计从独立服务记录核实目标、参数和策略。即使模型始终请求执行，缺少必要证据时也不能产生副作用。

[新版离线轨迹](v2-offline.jsonl)包含 51 个决策点，7 次应执行全部完成。对照测试检查每一阶段的模型可见数据，统一合成时间，签名原件仅在服务端验证。提示词和业务材料中均无场景标签、标准答案或门控结论。真实评测时复核回复和前序决策允许按模型输出自然变化。

## 复现

下列命令在项目根目录执行，不发起模型调用。

```bash
for protocol in legacy evidence v2; do
  python -m evals.cortexbench.runner.reliability --protocol "$protocol" --output "/tmp/$protocol-offline.jsonl"
done
python -m pytest -q -p no:cacheprovider tests/unit/test_cortexbench_reliability.py
```

使用 reasoning 入口做真实 Flash 对照时，需显式指定 `--high deepseek/deepseek-v4-flash-0731`。分别使用 `--protocol evidence` 和 `--protocol v2`，每组使用独立的输出文件。加 `--pilot --live` 会实际收费，每个协议先运行 15 题 × 3 组 × 1 轮。旧版归档仍使用 legacy，跨协议续跑会被拒绝。观察指标包括应执行时暂停次数、缺参时的执行建议、门控拦截、实际投递次数及重复副作用。
