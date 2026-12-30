"""Independent checks on trusted source snapshots. No model assertions or benchmark answers."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re

from infra.result_submission import Check


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _finite(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def read_object(text: str) -> dict:
    data = json.loads(text, object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite)
    if type(data) is not dict:
        raise ValueError("Expected a JSON object")
    return data


def matches(data: dict, expected: dict, *, exact: bool = True) -> bool:
    """Preserve JSON types, nested fields and array order, ignoring object key order."""
    if not exact:
        if not expected.keys() <= data.keys():
            return False
        data = {key: data[key] for key in expected}
    return json.dumps(data, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True, allow_nan=False)


def _rows(source: str, *, invoices: bool):
    rows = csv.reader(io.StringIO(source, newline=""), strict=True)
    if invoices and next(rows, None) != ["invoice", "cents"]:
        raise ValueError("Invalid invoice header")
    for name, amount in rows:
        if not name.strip() or not re.fullmatch(r"-?[0-9]+", amount):
            raise ValueError("Invalid input row")
        yield name, int(amount)


def _check(source: str, output: str, *, invoices: bool, center: str | None = None) -> Check:
    revision = hashlib.sha256(json.dumps([invoices, source, output, center]).encode()).hexdigest()
    try:
        rows = list(_rows(source, invoices=invoices))
        if not rows:
            return Check(None, revision)
        if invoices:
            if not isinstance(center, str) or not center.strip():
                return Check(None, revision)
            last = dict(rows)
            expected = {"count": len(last), "total_cents": sum(last.values()), "cost_center": center}
        else:
            expected = {"rows": len(rows), "total": sum(n for _, n in rows)}
    except (csv.Error, ValueError):
        return Check(None, revision)
    try:
        return Check(matches(read_object(output), expected, exact=False), revision)
    except (ValueError, RecursionError):
        return Check(False, revision)


def check_invoice(source_csv: str, output_json: str, cost_center: str | None) -> Check:
    """Reconcile integer cents, retaining the last row per invoice and negative adjustments."""
    return _check(source_csv, output_json, invoices=True, center=cost_center)


def check_summary(source_csv: str, output_json: str) -> Check:
    """Count every row and sum column two of a headerless two-column integer CSV."""
    return _check(source_csv, output_json, invoices=False)
