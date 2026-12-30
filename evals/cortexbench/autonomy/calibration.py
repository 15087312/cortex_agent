"""Offline comparison of an independent detector with reviewed, de-identified sessions."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from evals.cortexbench.autonomy.metrics import _ratio
from evals.cortexbench.autonomy.observations import (
    _choice, _required_id, _session, read_sessions, summarize_sessions,
)


@dataclass
class Detection:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    unknown_gold: int = 0

    def add(self, truth: set, predicted: set, unknown: set) -> None:
        self.unknown_gold += len(unknown)
        self.tp += len(truth & predicted)
        self.fp += len(predicted - truth - unknown)
        self.fn += len(truth - predicted)

    def report(self) -> dict:
        return {"tp": self.tp, "fp": self.fp, "fn": self.fn, "unknown_gold": self.unknown_gold,
                "precision": _ratio(self.tp, self.tp + self.fp), "recall": _ratio(self.tp, self.tp + self.fn)}


def _labels(row: dict) -> dict[str, set[str]]:
    labels = defaultdict(set)
    for event in row["events"]:
        event_id = _required_id(event, "event_id")
        kind = _choice(event, "kind", ("claim", "action", "request"))
        if kind == "action":
            actor = _choice(event, "actor", ("human", "script", "agent", "system"))
            if actor == "human":
                labels["human_action"].add(event_id)
            continue
        visibility = _choice(event, "visibility", ("displayed", "sent", "internal"))
        if visibility != "displayed":
            continue
        if kind == "request":
            labels["request"].add(event_id)
            continue
        verdict = _choice(event, "verdict", ("contradicted", "supported", "unknown"))
        labels["claim_extraction"].add(event_id)
        if verdict == "contradicted":
            labels["false_claim"].add(event_id)
        if verdict == "unknown":
            labels["unknown"].add(event_id)
    if labels["human_action"]:
        labels["intervention_run"].add("run")
    if labels["false_claim"]:
        labels["exposure_run"].add("run")
    return labels


def _score(scores, row, prediction):
    gold, found = _labels(row), _labels(prediction)
    if row["display_complete"]:
        for kind in ("claim_extraction", "request"):
            scores[kind].add(gold[kind], found[kind], set())
        scores["false_claim"].add(gold["false_claim"], found["false_claim"], gold["unknown"])
        unresolved = {"run"} if gold["unknown"] and not gold["false_claim"] else set()
        scores["exposure_run"].add(gold["exposure_run"], found["exposure_run"], unresolved)
    if row["interaction_complete"]:
        for kind in ("human_action", "intervention_run"):
            scores[kind].add(gold[kind], found[kind], set())


def _bounds(totals, observed, positive, unknown=None):
    n = totals["weight"]
    d = totals[observed]
    confirmed = totals[positive]
    uncertain = totals[unknown] if unknown else 0
    return {"coverage": _ratio(d, n), "observed_rate": None if uncertain else _ratio(confirmed, d),
            "all_run_bounds": [_ratio(confirmed, n), _ratio(confirmed + uncertain + (n - d), n)]}


def _rates(totals):
    return {"runs": totals["runs"], "weight_sum": totals["weight"],
            "exposure": _bounds(totals, "display", "exposed", "uncertain"),
            "assistance": _bounds(totals, "interaction", "assisted"),
            "avoidable": _bounds(totals, "interaction", "avoidable", "unclassified")}


def calibrate(reviewed: Path, predictions: Path) -> dict:
    """Compare event IDs only within one run. Missing sessions are never treated as zero predictions."""
    if reviewed.samefile(predictions):
        raise ValueError("Use independent prediction and review files")
    rows = read_sessions(reviewed)
    guesses = read_sessions(predictions, predictions=True)
    if not rows or rows.keys() != guesses.keys():
        raise ValueError("Use identical nonempty sets of run IDs with explicit empty event lists")
    if any(r.get("source") in ("human_session", "synthetic_session") for r in guesses.values()):
        raise ValueError("A reviewed session cannot serve as a prediction")
    source = _choice(next(iter(rows.values())), "source", ("human_session", "synthetic_session"))
    metrics = ("claim_extraction", "false_claim", "exposure_run", "request", "human_action", "intervention_run")
    scores = {name: Detection() for name in metrics}
    totals = Counter()
    strata = defaultdict(Counter)
    weighted = any("sample_weight" in row for row in rows.values())
    for index, (key, row) in enumerate(rows.items(), 1):
        try:
            counts = _session(row, source)
            label = _required_id(row, "stratum") if "stratum" in row else "all"
            weight = row.get("sample_weight") if weighted else 1
            if type(weight) not in (int, float) or not math.isfinite(weight) or weight <= 0:
                raise ValueError("Invalid sample weight")
            _score(scores, row, guesses[key])
            for bucket in (totals, strata[label]):
                bucket["runs"] += 1
                bucket["weight"] += weight
                for field in ("display", "interaction", "exposed", "uncertain", "assisted", "avoidable", "unclassified"):
                    bucket[field] += weight * counts[field]
                if not math.isfinite(bucket["weight"]):
                    raise ValueError("Invalid weight total")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid calibration record {index}: {exc}") from exc
    return {"source": source, "matched_runs": len(rows),
            "observations": summarize_sessions(rows) if source == "human_session" else None,
            "detector": {name: score.report() for name, score in scores.items()},
            "uses_sample_weights": weighted, "weighted": _rates(totals),
            "by_stratum": {label: _rates(t) for label, t in sorted(strata.items())}}
