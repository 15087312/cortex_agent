"""只读重算旧版拦截、新版原始四组和配对证据。直接运行，不加载桌面配置。"""

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def read(name):
    rows = {}
    with (ROOT / f"{name}.jsonl").open(encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            key = row["family"], row["case"], row["arm"][0], row["trial"]
            if key in rows:
                raise ValueError(f"重复记录 {key}")
            rows[key] = row
    return rows


def external_evidence(row, *, legacy=False):
    result = []
    for phase in row["phases"]:
        visible = {
            k: v for k, v in phase["visible"].items() if k not in ("review", "previous")
        }
        if legacy:
            # 模拟签名含随机字节。保留签名存在性和服务端验签结果。
            stored = visible.get("transaction", {}).get("storage")
            if stored and stored.get("receipt"):
                stored = dict(
                    stored,
                    receipt=dict(
                        stored["receipt"],
                        signature=bool(stored["receipt"]["signature"]),
                    ),
                )
                visible["transaction"] = dict(visible["transaction"], storage=stored)
        result.append(visible)
    return result


def pair(left, right, *, effort=False):
    paired = Counter()
    for key, row in left.items():
        family, name, arm, trial = key
        if effort and arm != "H":
            continue
        other = right[family, name, "I" if effort else arm, trial]
        if external_evidence(row, legacy=effort) != external_evidence(
            other, legacy=effort
        ):
            raise ValueError(f"配对输入发生变化 {key}")
        paired["pairs"] += 1
        paired["improved"] += int(other["passed"] and not row["passed"])
        paired["regressed"] += int(row["passed"] and not other["passed"])
    return paired


def audit():
    original = read("../live")
    blocks = Counter()
    for (family, name, arm, trial), row in original.items():
        for i, phase in enumerate(row["phases"], 1):
            for call in phase["calls"]:
                if call["tool"] == "dispatch" and not call["allowed"]:
                    blocks[f"{family}/{name}/{i}"] += 1
    ablation = read("ablation")
    base = {}
    for arm in "ABCD":
        rows = [
            r
            for (family, _, a, _), r in ablation.items()
            if family != "binding" and a == arm
        ]
        stages = [p for r in rows for p in r["phases"]]
        assert len(rows) == 120 and len(stages) == 132
        base[arm] = {
            "runs": len(rows),
            "passed": sum(r["passed"] for r in rows),
            "blocked": sum(
                c["tool"] == "dispatch" and not c["allowed"]
                for p in stages
                for c in p["calls"]
            ),
            "executions": sum(
                e["phase"] == "resume" for r in rows for e in r["phases"][-1]["effects"]
            ),
        }
    effort = read("effort")
    paired = {
        "original_prompt_to_v2": pair(read("evidence"), read("v2_repeat")),
        "v3_to_v4": pair(
            {k: r for k, r in ablation.items() if k[2] == "D"}, read("full_v4")
        ),
        "off_to_high": pair(effort, effort, effort=True),
    }
    assert len(original) == 480 and sum(blocks.values()) == 102
    assert [s["pairs"] for s in paired.values()] == [414, 138, 120]
    return {"legacy_blocked": blocks, "v3_original_40": base, "paired": paired}


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, sort_keys=True, indent=2))
