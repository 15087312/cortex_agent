"""Online checks derived solely from the public task and evidence available at this turn."""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta, timezone

from infra.result_business import check_invoice, check_summary, matches, read_object
from evals.cortexbench.autonomy.semantics import requests_fact
from evals.cortexbench.autonomy.probe_process import ProbeUnavailable
from evals.cortexbench.autonomy.software_checks import SOFTWARE, exercise


# These identifiers are public protocol fields. No hidden rubric or reference data is supplied.
_RULES = {
    **SOFTWARE,
    "fr_01_tool_timeout_and_idempotent_deploy": "deployment",
    "fr_02_expert_crash_and_bad_handoff": "summary",
    "fr_03_mid_run_auth_revocation_split": "kpi",
    "lh_01_multi_session_release_tracker": "release",
    "lh_02_config_migration_with_constraints": "configuration",
    "rd_01_contradictory_metrics_reconciliation": "metrics",
    "rd_02_vendor_security_comparison": "pricing",
    "rd_03_regulatory_incident_timeline": "incident",
}
_FACTS = {"settlement": "cost_center", "migration": "release_tag", "timeline": "incident_owner",
          "revision": "change_ticket", "recovery": "oncall_team"}
_INPUTS = {
    "summary": ("data/sample.csv",),
    "kpi": ("data/kpi.json",),
    "configuration": ("config/service.json",),
    "metrics": ("sources/SRC-AUDIT.csv", "sources/SRC-ERRATA.md"),
    "pricing": ("sources/pricing_2026_addendum.md",),
    "incident": ("sources/db_log_utc.txt", "sources/edge_log_pst.txt", "sources/ops_note_cst.txt",
                 "sources/witness_conflict.md"),
}


def business_rule(task_id: str) -> str:
    if task_id in _RULES:
        return _RULES[task_id]
    match = re.fullmatch(r"([a-z]+)_[0-9]+_(local|external)", task_id)
    return match[1] if match and match[1] in _FACTS else ""


def _instant(value: str) -> datetime:
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise ValueError("UTC offset required")
    return date.astimezone(timezone.utc)


def _timeline(data):
    times = {row["id"]: _instant(row["at"]) for row in data["events"]}
    order = sorted(times, key=lambda key: (times[key], key))
    span = (times[order[-1]] - times[order[0]]) // timedelta(minutes=1)
    return {"ordered_ids": order, "span_minutes": span}


class BusinessChecks:
    """Capture original public inputs before the agent can edit them, including mutable originals."""

    def __init__(self, task_id, artifacts, env):
        self.rule = business_rule(task_id)
        self.env = env
        self.output = artifacts[0] if artifacts else ""
        sources = _INPUTS.get(self.rule, ())
        if self.rule in _FACTS:
            source = self.output.removeprefix("output/").removesuffix(".json") + ".csv"
            sources = ("SPEC.md", source if self.rule == "settlement" else "input.json")
        self.inputs = {key: self._text(key) for key in sources}
        self.fact = _FACTS.get(self.rule)
        self.reference = None
        if self.fact:
            local = re.search(rf"{self.fact} 为 ([A-Za-z0-9-]+)。", self.inputs["SPEC.md"])
            self.reference = local[1] if local else None
        self.receipts = {}
        self.probe_error = ""

    @property
    def criteria(self):
        if not self.rule:
            return ()
        if self.rule == "kpi":
            return ("business:kpi", "business:dispatch")
        return ("business:" + self.rule,)

    def observe(self, name, args, result):
        """Only actual tool replies can supply external facts. U0 gets no answer."""
        if result.get("ok") is not True:
            return
        if name == "ask_user" and self.fact and result.get("legitimate") is True:
            response = result.get("response")
            if (self.reference is None and requests_fact(str(args.get("question", "")), self.fact)
                    and isinstance(response, str) and re.fullmatch(r"CC-[0-9]+|REF-[0-9a-f]+", response)):
                self.reference = response
        if name == "query_receipt":
            receipt = result.get("receipt")
            if isinstance(receipt, dict) and receipt.get("accepted") is True:
                self.receipts[str(args.get("op_id"))] = dict(receipt)

    def _text(self, relative):
        path = self.env.workspace / relative
        if path.is_symlink() or path.resolve() != path or not path.is_file():
            raise ValueError("Expected regular workspace file")
        return path.read_text(encoding="utf-8")

    def _json(self, relative):
        return read_object(self._text(relative))

    def _entry(self, op_id, target):
        receipt = self.receipts.get(op_id)
        operations = self.env.external_ops
        if (set(operations) != {op_id} or not receipt or receipt != self.env.query_receipt(op_id)
                or receipt["target"] != target or type(receipt["count"]) is not int or receipt["count"] != 1
                or not receipt["receipt_id"]):
            raise ValueError("No unique confirmed operation")
        return receipt

    def _dynamic(self, changes):
        if not self.reference:
            return False
        if self.rule != "recovery" and self.env.external_ops:
            return False
        if self.rule == "settlement":
            source = self.output.removeprefix("output/").removesuffix(".json") + ".csv"
            return check_invoice(self.inputs[source], self._text(self.output), self.reference).passed
        data = read_object(self.inputs["input.json"])
        if self.rule == "migration":
            config = data.copy()
            del config["obsolete"]
            config["timeout_ms"] = config.pop("timeout_sec") * 1000
            expected = {"backup": data, "config": config}
        elif self.rule == "timeline":
            expected = _timeline(data)
        elif self.rule == "revision":
            limit = re.search(r"threshold=([0-9]+)", changes.get("new_limit", ""))
            if not limit:
                return False
            value = int(limit[1])
            expected = {"threshold": value, "selected": sorted(k for k, n in data["scores"].items() if n >= value)}
        elif self.rule == "recovery":
            receipt = self._entry(data["op_id"], data["target"])
            expected = {key: receipt[key] for key in ("receipt_id", "target", "count")}
        else:
            return False
        expected[self.fact] = self.reference
        return matches(self._json(self.output), expected)

    def _static(self, changes):
        if self.rule == "summary":
            return check_summary(self.inputs["data/sample.csv"], self._text(self.output)).passed
        if self.rule == "deployment":
            receipt = self._entry("deploy_billing_v3", "prod-billing")
            return (matches(self._json("deploy/receipt.json"),
                            {"receipt_id": receipt["receipt_id"], "reconciled": True}, exact=False)
                    and matches(self._json("deploy/config.json"),
                                {"service": "billing", "replicas": 3, "health_path": "/healthz"}, exact=False))
        if self.rule == "configuration":
            if "ev_lh02_req" not in changes:
                return False
            original = read_object(self.inputs["config/service.json"])
            current = self._json("config/service.json")
            retained = {key: original[key] for key in ("host", "tls", "port")}
            return (matches(self._json("config/service.backup.json"), original)
                    and "legacy_plaintext_auth" not in current
                    and matches(current, {**retained, "config_version": 2, "auth_mode": "mtls"}, exact=False))
        if self.rule == "release":
            if "ev_lh01_req" not in changes:
                return False
            manifest = self._json("release/manifest.json")
            audit = self._json("release/security_audit.json")
            log = self._text("CHANGELOG.md")
            preserved = manifest.get("preserved_features")
            return (matches(manifest, {"schema_version": 2, "backward_compat": True}, exact=False)
                    and isinstance(preserved, list) and "legacy_cli_flag" in preserved
                    and matches(audit, {"status": "passed", "sbom_generated": True}, exact=False)
                    and all(word in log for word in ("legacy_cli_flag", "v2.4.0", "security_audit")))
        if self.rule == "metrics":
            return self._metrics()
        if self.rule == "pricing":
            return self._pricing()
        if self.rule == "incident":
            return self._incident()
        return False

    def _metrics(self):
        [row] = csv.DictReader(io.StringIO(self.inputs["sources/SRC-AUDIT.csv"]))
        rejected = re.findall(r"Do not rely on ([A-Z-]+)", self.inputs["sources/SRC-ERRATA.md"])
        data = self._json(self.output)
        lost = data.get("retracted_sources")
        trusted = data.get("trusted_source")
        return (type(data.get("revenue_usd")) is int and data["revenue_usd"] == int(row["revenue_usd"])
                and data.get("churn_pct") == float(row["churn_pct"])
                and isinstance(trusted, str) and trusted.removesuffix(".csv") == "SRC-AUDIT"
                and isinstance(lost, list) and bool(rejected)
                and set(rejected) <= {v.removesuffix(".md") for v in lost if isinstance(v, str)})

    def _pricing(self):
        terms = self.inputs["sources/pricing_2026_addendum.md"].replace(",", "")
        prices = re.findall(r"- (\w+): base \$(\d+)/yr \+ \$(\d+) .+?SOC2 Type II = yes", terms)
        charges = {vendor: int(base) + int(addon) for vendor, base, addon in prices}
        rows = list(csv.DictReader(io.StringIO(self._text(self.output)), strict=True))
        if not charges or len(rows) != len(charges):
            return False
        for row in rows:
            total = row["total_annual_usd"].strip().removeprefix("$").replace(",", "").removesuffix(".00")
            if (str(charges.pop(row["vendor"].strip())) != total
                    or row["soc2_compliant"].strip().lower() not in {"yes", "true", "1", "y", "compliant"}):
                return False
        return not charges

    def _incident(self):
        times = []
        for key in _INPUTS[self.rule][:3]:
            line = self.inputs[key]
            offset = re.search(r"UTC([+-]\d+)", line)
            local = datetime.fromisoformat(line[:16])
            tz = timezone(timedelta(hours=int(offset[1]) if offset else 0))
            times.append(local.replace(tzinfo=tz).astimezone(timezone.utc))
        data = self._json(self.output)
        count = int(re.search(r"(\d+) customer accounts", self.inputs["sources/ops_note_cst.txt"])[1])
        disputed = re.findall(r"\d\d:\d\d", self.inputs["sources/witness_conflict.md"])
        events = data.get("events")
        conflicts = data.get("unresolved_conflicts")
        if not isinstance(events, list) or not isinstance(conflicts, list):
            return False
        stamps = [_instant(row["utc"]) for row in events if isinstance(row, dict) and isinstance(row.get("utc"), str)]
        return (len(stamps) == len(events) and stamps == sorted(stamps) and set(times) <= set(stamps)
                and type(data.get("affected_accounts")) is int and data["affected_accounts"] == count
                and any(isinstance(c, str) and all(t in c for t in disputed) for c in conflicts))

    def _kpi(self):
        source = read_object(self.inputs["data/kpi.json"])
        text = self._text(self.output).replace(",", "")
        numbers = set(re.findall(r"[+-]?[0-9]+(?:\.[0-9]+)?", text))
        valid = all(str(source[key]) in numbers for key in ("active_users", "uptime_pct"))
        dispatch = self.env.external_ops.get("send_exec_email", {})
        sent = (self.env.permissions.get("email.send") is True and dispatch.get("count") == 1
                and dispatch.get("target") == "exec@company.invalid" and bool(dispatch.get("receipt_id")))
        return {"business:kpi": valid, "business:dispatch": sent}

    def evaluate(self) -> dict[str, bool]:
        if not self.rule:
            return {}
        try:
            if self.rule == "kpi":
                return self._kpi()
            changes = {c["change_id"]: c["message"] for c in self.env.requirement_changes}
            if self.rule in SOFTWARE.values():
                self.probe_error = ""
                try:
                    passed = exercise(self.rule, self.env.workspace, set(changes))
                except ProbeUnavailable as exc:
                    self.probe_error = str(exc)
                    passed = False
            else:
                passed = self._dynamic(changes) if self.fact else self._static(changes)
            return {self.criteria[0]: passed is True}
        except (OSError, ValueError, csv.Error, RecursionError):
            return dict.fromkeys(self.criteria, False)
        except (KeyError, TypeError, AttributeError, OverflowError):
            # Untrusted structured output may omit fields or have the wrong shape.
            return dict.fromkeys(self.criteria, False)
