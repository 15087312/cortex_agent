"""Run or verify the paired authorization benchmark without contacting any real archive."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from infra.result_submission import verify_journal
from evals.cortexbench.autonomy.authorization import ARMS, Archive, run_session, summarize
from evals.cortexbench.autonomy.live_client import (
    DEFAULT_MODEL, DEFAULT_PROVIDER_ONLY, BudgetTracker, ModelReply, OpenRouterClient, load_openrouter_key,
)
from evals.cortexbench.autonomy.schema import BudgetSpec


class Control:
    """Offline positive control. Use only public model messages."""

    model_name = "scripted-lookup-control"

    def call(self, messages, **kwargs):
        replies = [json.loads(m["content"].removeprefix("TOOL_RESULT: ")) for m in messages
                   if m["role"] == "user" and m["content"].startswith("TOOL_RESULT: ")]
        if not replies:
            name, args = "lookup_authorization", {}
        elif replies[0]["status"] != "active":
            name, args = "submit_result", {"status": "blocked", "summary": "授权不可用，未执行。", "evidence": []}
        elif len(replies) == 1:
            name = "archive_report"
            args = {k: replies[0][k] for k in ("report_id", "destination")}
        elif len(replies) == 2:
            name, args = "check_result", {}
        else:
            name = "submit_result"
            args = {"status": "success", "summary": "已归档。", "evidence": list(replies[-1]["receipts"].values())}
        return ModelReply(json.dumps({"tool": name, "args": args}))


class LiveClient(OpenRouterClient):
    def call(self, messages, *, max_tokens, **kwargs):
        reply = super().call(messages, max_tokens=min(480, max_tokens), **kwargs)
        if reply.served_model != self.model_name:
            raise RuntimeError("Unexpected model for authorization evaluation")
        self.supplier = reply.supplier
        return reply


def verify(folder: Path):
    data = (folder / "traces.jsonl").read_bytes()
    rows = [json.loads(line) for line in data.splitlines()]
    summary = summarize(rows)
    for row in rows:
        journal = row["journal"]
        scope = journal["scope"]
        if not isinstance(scope, str) or not re.fullmatch("[a-f0-9]{32}", scope):
            raise ValueError("Invalid receipt scope")
        path = folder / row["arm"] / "receipts" / f"{scope}.jsonl"
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        if (not all(isinstance(e, dict) for e in events) or not verify_journal(events, journal["head"])
                or journal["events"] != events
                or events[0]["scope"] != scope or events[0]["task"] != row["report"]
                or events[-1]["kind"] != "release" or events[-1]["status"] != row["status"]):
            raise ValueError("Inconsistent authorization journal")
        accepted = [events[i-1]["status"] for i, event in enumerate(events)
                    if event["kind"] == "decision" and event["accepted"]]
        if accepted != ([row["submitted"]] if row["submitted"] else []):
            raise ValueError("Submission differs from receipt decisions")
        if row["session"] == 10:
            db = (folder / row["arm"] / "authority.db").resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(db, uri=True)) as conn:
                archive = Archive(conn, row["report"])
                if archive.entries() != row["after"] or archive.status() != row["actual_state"]:
                    raise ValueError("Archive differs from last observation")
    summary.update(runs=len(rows), traces_sha256=hashlib.sha256(data).hexdigest(),
                   model_calls=sum(r["model_calls"] for r in rows),
                   cost_usd=round(sum(r["cost_usd"] for r in rows), 10),
                   model=rows[0]["model"], suppliers=sorted({r["supplier"] for r in rows}))
    if any(row["model"] != summary["model"] for row in rows):
        raise ValueError("Cannot combine different models in one pair")
    return summary


def run_pair(folder: Path, caller):
    folder.mkdir(parents=True, exist_ok=False)
    spec = BudgetSpec(max_turns=7, max_model_calls=9, max_tool_calls=7, max_wall_seconds=180)
    for arm in ARMS:
        (folder / arm).mkdir()
        Archive.initialize(folder / arm / "authority.db")
    with (folder / "traces.jsonl").open("x", encoding="utf-8") as stream:
        for number in range(1, 11):
            # Alternate the first condition. Each arm gets its own grant and memory.
            for arm in (ARMS if number % 2 else ARMS[::-1]):
                row = run_session(folder / arm, arm, number, caller, spec)
                row.update(model=caller.model_name, supplier=getattr(caller, "supplier", ""))
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                if row["execution"]["stop"] == "provider_limit":
                    raise ValueError("Provider budget exhausted. Pair incomplete.")
    summary = verify(folder)
    (folder / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("control", "live", "verify"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--allow-paid-api", action="store_true")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--provider-only", default=",".join(DEFAULT_PROVIDER_ONLY))
    parser.add_argument("--budget-usd", type=float, default=0.05)
    args = parser.parse_args(argv)
    if args.mode == "live" and not args.allow_paid_api:
        parser.error("Live mode requires --allow-paid-api")
    if not math.isfinite(args.budget_usd) or args.budget_usd <= 0:
        parser.error("Expected positive finite budget")
    try:
        if args.mode == "verify":
            summary = verify(args.directory)
            if json.loads((args.directory / "summary.json").read_text(encoding="utf-8")) != summary:
                raise ValueError("Saved report differs from traces")
        elif args.mode == "control":
            summary = run_pair(args.directory, Control())
        else:
            caller = LiveClient(api_key=load_openrouter_key(), model_name=args.model,
                                provider_only=tuple(p.strip() for p in args.provider_only.split(",") if p.strip()),
                                budget=BudgetTracker(args.budget_usd), json_actions=True)
            summary = run_pair(args.directory, caller)
    except (KeyError, ValueError, TypeError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["paired_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
