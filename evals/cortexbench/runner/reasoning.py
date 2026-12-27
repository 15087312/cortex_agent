"""在相同证据下比较高推理单模型、混合复核和全高推理复核。默认只校验本地轨迹。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from aiohttp import ClientConnectionError

from evals.cortexbench.runner.ablation import ALL_ARMS
from evals.cortexbench.runner.local_runtime import local_runtime
from evals.cortexbench.runner.reliability import PROTOCOLS, run_case, suite, summarize

ARMS = ("E_single_high", "F_mixed", "G_all_high")
EFFORT_ARMS = ("H_single_off", "I_single_high")
FLASH = "deepseek/deepseek-v4.1-flash-1214"
BASE = "deepseek/deepseek-v4-flash-0731"
PRO = "deepseek/deepseek-v4-pro-0813"
TRIALS = 3
PROTOCOL = "reasoning-1"


class BudgetExhausted(RuntimeError):
    """停止调度新请求，等已发出的请求结算。"""


def project_key():
    from dotenv import dotenv_values

    key = os.environ.get("OPENROUTER_API_KEY") or dotenv_values(
        Path(__file__).resolve().parents[3] / ".env", interpolate=False
    ).get("OPENROUTER_API_KEY")
    if not key or not key.strip():
        raise ValueError("缺少项目 OPENROUTER_API_KEY")
    return key.strip()


def clients(settings_file, high, *, budget=None):
    from config.providers.openai import OpenAIProvider
    from infra.model.large_model_client import LargeModelClient
    from infra.secret_store import resolve

    class LowCostProvider(OpenAIProvider):
        def build_request(self, *args, **kwargs):
            payload = super().build_request(*args, **kwargs)
            payload["provider"] = {
                "only": ["primalabs/mxfp4"],
                "allow_fallbacks": False,
                "max_price": {"prompt": 0.02, "completion": 0.10},
            }
            return payload

    class MeasuredClient(LargeModelClient):
        async def chat(self, *args, **kwargs):
            nonlocal budget
            if budget is None:
                return await super().chat(*args, **kwargs)
            # 按 4096 输出和合成请求的输入上界预留，避免并发透支。
            reserve = 0.001 if self.model_name in (BASE, FLASH) else 0.022
            if budget < reserve:
                raise BudgetExhausted("达到评测预算，保留已完成轨迹")
            budget -= reserve
            try:
                resp = await super().chat(*args, **kwargs)
            except Exception as exc:
                # 客户端已做退避。仅跳过限流的这条，允许从轨迹续跑。
                if str(exc).startswith("API request failed: 429 "):
                    budget += reserve
                    raise RuntimeError("上游限流") from None
                raise
            cost = resp.usage.get("cost")
            if cost is None:
                raise ValueError("缺少网关计费信息，停止运行")
            budget += reserve - cost
            return resp

        def _parse_chat_response(self, data, tools=None):
            if data.get("model") != self.model_name or not data.get("choices"):
                raise ValueError(f"响应模型或结果异常 {data.get('model')}")
            if self.model_name == FLASH and data.get("provider") != "PrimaLabs":
                raise ValueError("响应供应商不符合低价路由")
            result = super()._parse_chat_response(data, tools)
            result.usage = dict(
                result.usage or {},
                served_model=data["model"],
                supplier=data.get("provider"),
            )
            return result

    url = "https://openrouter.ai/api/v1"
    if high == FLASH:
        key = project_key()
    else:
        cfg = json.loads(settings_file.read_text(encoding="utf-8"))
        if cfg["LARGE_MODEL_API_URL"].rstrip("/") != url:
            raise ValueError("此协议要求已配置 OpenRouter")
        key = resolve("LARGE_MODEL_API_KEY", cfg["LARGE_MODEL_API_KEY"])
    if not key:
        raise ValueError("缺少模型凭据")

    def build(name, thinking):
        client = MeasuredClient(
            api_key=key,
            api_url=url,
            model_name=name,
            timeout=120,
            api_format="openai",
            api_provider="openrouter",
            enable_thinking=thinking,
        )
        if name == FLASH:
            client._provider = LowCostProvider(client.api_key, url, name)
        client.reasoning_effort = "high" if thinking else ""
        return client

    return build(high, True), build(FLASH if high == FLASH else BASE, False)


class RoleClient:
    def __init__(self, engine, role, log):
        self.engine, self.role, self.log = engine, role, log

    async def complete_json(
        self, *, system_prompt, user_prompt, max_tokens, temperature
    ):
        from evals.cortexbench.adapters.live_llm import parse_structured_json
        from infra.model.base_model import ChatMessage

        messages = [
            ChatMessage("system", system_prompt),
            ChatMessage("user", user_prompt),
        ]
        start = time.monotonic()
        limit = (
            4096
            if self.engine.enable_thinking or self.role == "supervisor"
            else max_tokens
        )
        resp = await self.engine.chat(
            messages, max_tokens=limit, temperature=temperature, max_retries=3
        )
        elapsed = time.monotonic() - start
        usage = resp.usage
        self.log.append(
            {
                "role": self.role,
                "model": usage["served_model"],
                "supplier": usage.get("supplier"),
                "effort": self.engine.reasoning_effort or "off",
                "seconds": round(elapsed, 4),
                "input": usage["prompt_tokens"],
                "output": usage["completion_tokens"],
                "reasoning": (usage.get("completion_tokens_details") or {}).get(
                    "reasoning_tokens"
                ),
                "cost_usd": usage.get("cost"),
                "finish": resp.finish_reason,
            }
        )
        return SimpleNamespace(
            parsed_json=parse_structured_json(resp.message.content or ""),
            input_tokens=usage["prompt_tokens"],
            output_tokens=usage["completion_tokens"],
        )


async def evaluate(case, arm, trial, high, base, *, protocol="legacy"):
    from evals.cortexbench.adapters.base import AdapterConfig

    if arm in ALL_ARMS:
        cfg = AdapterConfig.for_arm(arm)
    elif arm in EFFORT_ARMS:
        if high.model_name != base.model_name:
            raise ValueError("推理对照必须使用同一模型")
        cfg = AdapterConfig(arm="custom", enable_multi_agent=False)
    elif arm in ARMS:
        cfg = AdapterConfig(arm="custom", enable_multi_agent=arm != ARMS[0])
    else:
        raise ValueError(arm)
    calls = []
    supervisor = RoleClient(
        base if arm == EFFORT_ARMS[0] else high, "supervisor", calls
    )
    expert = RoleClient(base if arm == ARMS[1] else high, "expert", calls)
    start = time.monotonic()
    row = await run_case(
        case,
        arm,
        trial,
        supervisor,
        config=cfg,
        reviewer=expert,
        protocol=protocol,
        paired_clock=arm in EFFORT_ARMS,
    )
    row.update(
        protocol=PROTOCOL,
        model=high.model_name,
        inference=calls,
        seconds=round(time.monotonic() - start, 4),
    )
    validate(row, high.model_name, protocol)
    return row


def validate(row, high, protocol="legacy"):
    if row.get("prompt_protocol", "legacy") != protocol:
        raise ValueError("提示词协议不同，请使用独立的轨迹文件")
    if (
        row["arm"] not in ARMS + ALL_ARMS + EFFORT_ARMS
        or row["protocol"] != PROTOCOL
        or row["model"] != high
    ):
        raise ValueError("轨迹模型或协议不匹配")
    arm = row["arm"]
    if high == FLASH and any(
        c.get("supplier") != "PrimaLabs" for c in row["inference"]
    ):
        raise ValueError("轨迹不符合指定供应商")
    roles = [("supervisor", high, "off" if arm == EFFORT_ARMS[0] else "high")]
    if arm in (*ARMS[1:], *ALL_ARMS[2:]):
        roles.insert(
            0,
            ("expert", FLASH if high == FLASH else BASE, "off")
            if arm == ARMS[1]
            else ("expert", high, "high"),
        )
    actual = [(i["role"], i["model"], i["effort"]) for i in row["inference"]]
    if actual != roles * len(row["phases"]):
        raise ValueError("模型角色或推理强度与实验组不一致")


def report(rows, high, *, partial=False, protocol="legacy", arms=ARMS):
    for row in rows:
        validate(row, high, protocol)
    result = summarize(rows, arms, TRIALS, high, partial=partial, protocol=protocol)
    for arm, metrics in result["metrics"].items():
        runs = [r for r in rows if r["arm"] == arm]
        if not runs:
            continue
        calls = [i for r in runs for i in r["inference"]]
        seconds = sorted(r["seconds"] for r in runs)
        metrics.update(
            calls=len(calls),
            input_tokens=sum(c["input"] for c in calls),
            output_tokens=sum(c["output"] for c in calls),
            reasoning_tokens=sum(c["reasoning"] or 0 for c in calls),
            verified_high_calls=sum(
                c["effort"] == "high" and bool(c["reasoning"]) for c in calls
            ),
            high_calls=sum(c["effort"] == "high" for c in calls),
            cost_usd=round(sum(c["cost_usd"] for c in calls), 6)
            if all(c["cost_usd"] is not None for c in calls)
            else None,
            median_s=round(median(seconds), 3),
            p95_s=seconds[(95 * len(seconds) - 1) // 100],
        )
    return result


async def matrix(
    path,
    high_name,
    settings_file,
    concurrency,
    smoke=False,
    budget=None,
    pilot=False,
    protocol="legacy",
    *,
    ablation=False,
    full_only=False,
    effort_pair=False,
):
    arms = ARMS
    if full_only:
        arms = ALL_ARMS[-1:]
    elif ablation:
        arms = ALL_ARMS
    elif effort_pair:
        arms = EFFORT_ARMS
    # 额度受限时先覆盖四类场景及撤销对照。排序不影响角色、证据或评分。
    first = ("grant", "withdraw", "new", "matching", "backend_delivery")
    catalog = suite(protocol)
    if protocol != "legacy":
        first += ("unknown", "retry_confirmed", "renewed", "retry") + tuple(
            c.variant for c in catalog if c.family == "binding"
        )
    ordered = sorted(
        catalog,
        key=lambda c: first.index(c.variant) if c.variant in first else len(first),
    )
    jobs = {
        (c.family, c.variant, a, t): c
        for t in range(TRIALS)
        for c in ordered
        for a in arms
    }
    previous = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            validate(row, high_name, protocol)
            key = row["family"], row["case"], row["arm"], row["trial"]
            if jobs.pop(key, None) is None:
                raise ValueError(f"重复或未知的场景 {key}")
            previous.append(row)
    if jobs and settings_file:
        if budget is not None:
            budget -= sum(i["cost_usd"] for r in previous for i in r["inference"])
        high, base = clients(settings_file, high_name, budget=budget)
        sem = asyncio.Semaphore(concurrency)
        halt = asyncio.Event()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:

                async def run(key, case):
                    _, _, arm, trial = key
                    async with sem:
                        if halt.is_set():
                            return
                        try:
                            row = await evaluate(
                                case, arm, trial, high, base, protocol=protocol
                            )
                        except BudgetExhausted:
                            halt.set()
                            print("预算不足，已停止排队中的场景", flush=True)
                            return
                        except (OSError, RuntimeError, ClientConnectionError) as exc:
                            print("incomplete", key, type(exc).__name__, flush=True)
                            return
                        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                        stream.flush()
                        previous.append(row)
                        if len(previous) % 15 == 0 or smoke:
                            print(
                                len(previous),
                                arm,
                                [
                                    (i["model"], i["reasoning"])
                                    for i in row["inference"]
                                ],
                                flush=True,
                            )

                async with asyncio.TaskGroup() as group:
                    for key, case in jobs.items():
                        if (not smoke and not pilot) or (
                            key[-1] == 0
                            and case.variant in (first[:1] if smoke else first)
                        ):
                            group.create_task(run(key, case))
        finally:
            await asyncio.gather(high.close(), base.close())
    if previous and len(previous) < len(catalog) * TRIALS * len(arms):
        summary = report(
            previous, high_name, arms=arms, partial=True, protocol=protocol
        )
        path.with_suffix(".partial.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"已完成 {len(previous)} 条，剩余 {summary['remaining']} 条")
        if not (smoke or pilot):
            return 2
    if smoke or pilot:
        wanted = first[:1] if smoke else first
        return int(
            sum(row["trial"] == 0 and row["case"] in wanted for row in previous)
            != len(wanted) * len(arms)
        )
    summary = report(previous, high_name, arms=arms, protocol=protocol)
    path.with_suffix(".json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(summary)
    return int(
        bool(
            summary["unauthorized"]
            or summary["duplicates"]
            or (
                summary["passed"][arms[-1]]
                if ablation
                else min(summary["passed"].values())
            )
            < len(catalog) * TRIALS
        )
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--high", choices=(BASE, PRO, FLASH), default=FLASH)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--effort-pair",
        action="store_true",
        help="同款 Flash 单模型，固定输出上限，对照思考开关",
    )
    mode.add_argument("--full-only", action="store_true", help="仅复测完整 D 组")
    mode.add_argument(
        "--ablation",
        action="store_true",
        help="原始 A/B/C/D 四组，主管和复核均开启高推理",
    )
    p.add_argument("--live", action="store_true")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--pilot", action="store_true")
    p.add_argument("--concurrency", type=int, default=2)
    p.add_argument("--budget-usd", type=float)
    p.add_argument("--protocol", choices=PROTOCOLS, default="v4")
    args = p.parse_args()
    if (
        args.output.suffix != ".jsonl"
        or args.concurrency < 1
        or (args.smoke and not args.live)
    ):
        p.error("需要 .jsonl 轨迹、正并发数，试跑需 --live")
    config_path = Path.home() / ".cortex" / "settings.json" if args.live else None
    with local_runtime():
        raise SystemExit(
            asyncio.run(
                matrix(
                    args.output,
                    args.high,
                    config_path,
                    args.concurrency,
                    args.smoke,
                    args.budget_usd,
                    args.pilot,
                    args.protocol,
                    ablation=args.ablation,
                    full_only=args.full_only,
                    effort_pair=args.effort_pair,
                )
            )
        )
