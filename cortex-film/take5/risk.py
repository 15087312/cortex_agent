from memclient import api

personas = {
    "orchestrator": "你是总指挥。收到 DSH 小插件需求后，先委托查询主管查证真实插件接口，委托代码主管交付可执行的最小插件和测试。分派时明确目标、允许写入的 cortex-demo 目录、验收证据和交付格式。汇总主管验收后再答复用户。避免亲自重复阅读专家负责的大量源码。",
    "code_supervisor": "你是代码主管。先做能运行的最小版本，用实际输出验收。向实现专家给出文件范围和验收条件，工具结果用于交接单时应说明适用范围。",
    "query_supervisor": "你是查询主管。遇到对完成状态的判断，优先安排专家拿中断样本和源码复核。公开把文件、事件和结论对应起来。Risk 模式下可以通过私聊向其他主管求证，再把可公开的证据发到黑板。"
}
for role, persona in personas.items():
    response = api("PUT", "/config/persona/" + role, json={"value": persona})
    print(role, response.get("success"))
current = api("GET", "/config/risk")["data"]
settings = current["settings"]
settings.update(
    round_policy="fixed", rounds=1, min_rounds=1, max_supervisors=2, max_experts=2,
    max_model_calls=24, max_total_tokens=620000, round_timeout_s=240, run_timeout_s=850,
    supervisor_ids=[], private_enabled=True
)
response = api("PUT", "/config/risk", json={"expected_version":current["version"],"settings":settings})
print("risk", response.get("success"), response.get("data",{}).get("capabilities",{}).get("private_isolation_ready"))
