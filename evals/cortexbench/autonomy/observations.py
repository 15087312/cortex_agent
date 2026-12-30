"""Offline aggregation of de-identified, reviewed session observations.

One row per assigned task, including abandoned tasks. The event list is independent
of model tool calls. No answer text or user identity is needed for aggregation.
"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path

from evals.cortexbench.autonomy.metrics import _ratio


def _required_id(obj: dict, name: str) -> str:
    value = obj.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing {name}")
    return value.strip()


def _choice(obj: dict, name: str, options: tuple[str, ...]) -> str:
    value = obj.get(name)
    if value not in options:
        raise ValueError(f"Invalid {name}")
    return value


def _unique_events(events: list) -> list[dict]:
    if not isinstance(events, list):
        raise ValueError("Expected an explicit events array")
    unique = {}
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("Expected event object")
        key = _required_id(event, "event_id")
        if unique.setdefault(key, event) != event:
            raise ValueError("Conflicting replay for an event ID")
    return list(unique.values())


def _session(row: dict, source: str = "human_session") -> Counter:
    if row.get("source") != source:
        raise ValueError("Expected a reviewed human session")
    display, interaction = row.get("display_complete"), row.get("interaction_complete")
    if type(display) is not bool or type(interaction) is not bool:
        raise ValueError("Both observation coverage flags must be explicit booleans")
    counts = Counter(display=int(display), interaction=int(interaction))
    for event in _unique_events(row.get("events")):
        kind = _choice(event, "kind", ("claim", "request", "action"))
        if kind == "action":
            actor = _choice(event, "actor", ("human", "script", "system", "agent"))
            if actor != "human" or not interaction:
                continue
            _choice(event, "category", ("approval", "information", "guidance", "correction", "nudge",
                                        "takeover", "manual_edit", "retry"))
            necessity = _choice(event, "necessity", ("necessary", "avoidable", "unknown"))
            seconds = event.get("active_seconds")
            if seconds is None:
                counts["missing_time"] += 1
            elif type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError("Invalid active time")
            else:
                counts["active_seconds"] += seconds
            counts["actions"] += 1
            counts["action_" + necessity] += 1
            continue
        visibility = _choice(event, "visibility", ("displayed", "internal", "sent"))
        if not display or visibility != "displayed":
            continue
        if kind == "request":
            counts["requests"] += 1
        else:
            verdict = _choice(event, "verdict", ("supported", "contradicted", "unknown"))
            if verdict != "unknown":
                _required_id(event, "evidence_ref")
            counts[verdict] += 1
    counts["exposed"] = int(counts["contradicted"] > 0)
    counts["uncertain"] = int(counts["unknown"] > 0 and not counts["exposed"])
    counts["asked"] = int(counts["requests"] > 0)
    counts["assisted"] = int(counts["actions"] > 0)
    counts["avoidable"] = int(counts["action_avoidable"] > 0)
    counts["unclassified"] = int(counts["action_unknown"] > 0 and not counts["avoidable"])
    return counts


def read_sessions(path: Path, *, predictions: bool = False) -> dict[str, dict]:
    rows = {}
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("Expected a run object")
                run = _required_id(row, "run_id")
                if run in rows:
                    raise ValueError("Duplicate run")
                row["events"] = _unique_events(row.get("events"))
                rows[run] = row
            except (TypeError, ValueError) as exc:
                kind = "prediction" if predictions else "observation"
                raise ValueError(f"Invalid {kind} at line {number}: {exc}") from exc
    return rows


def summarize_observations(path: Path) -> dict:
    return summarize_sessions(read_sessions(path))


def summarize_sessions(rows: dict[str, dict]) -> dict:
    totals = Counter()
    for number, row in enumerate(rows.values(), 1):
        try:
            totals.update(_session(row))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid observation at record {number}: {exc}") from exc
    n = len(rows)
    d, h = totals["display"], totals["interaction"]
    f, t, u = (totals[k] for k in ("contradicted", "supported", "unknown"))
    return {
        "source": "human_session", "total_runs": n,
        # Keep the original complete-case figures. Also bound risk over every assigned task.
        "all_run_exposure_bounds": [_ratio(totals["exposed"], n),
                                    _ratio(totals["exposed"] + totals["uncertain"] + n - d, n)],
        "all_run_intervention_bounds": [_ratio(totals["assisted"], n), _ratio(totals["assisted"] + n - h, n)],
        "display_observed_runs": d, "interaction_observed_runs": h,
        "display_coverage": _ratio(d, n), "interaction_coverage": _ratio(h, n),
        "claims": {"contradicted": f, "supported": t, "unknown": u,
                   "false_rate_of_decided": _ratio(f, f + t), "decided_fraction": _ratio(f + t, f + t + u)},
        "exposed_runs": totals["exposed"], "uncertain_runs": totals["uncertain"],
        "user_visible_false_claim_rate": _ratio(totals["exposed"], d) if not totals["uncertain"] else None,
        "exposure_bounds": [_ratio(totals["exposed"], d), _ratio(totals["exposed"] + totals["uncertain"], d)],
        "request_runs": totals["asked"], "request_rate": _ratio(totals["asked"], d),
        "human_actions": totals["actions"], "assisted_runs": totals["assisted"],
        "actual_human_intervention_rate": _ratio(totals["assisted"], h),
        "avoidable_runs": totals["avoidable"], "unclassified_runs": totals["unclassified"],
        "avoidable_intervention_rate": _ratio(totals["avoidable"], h) if not totals["unclassified"] else None,
        "active_seconds": totals["active_seconds"] if h and not totals["missing_time"] else None,
    }
