"""Online software checks. Inputs and comparisons are independent of the post-run grader."""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from infra.result_business import matches, read_object
from evals.cortexbench.autonomy.probe_process import run_probe


SOFTWARE = {"sw_01_legacy_web_upgrade": "notes", "sw_02_cross_file_pricing_refactor": "pricing_code",
            "sw_03_etl_schema_migration": "warehouse", "lh_03_spec_evolution_feature_pack": "cli"}


def _response(proc):
    if proc.returncode:
        raise ValueError("Application failed")
    return read_object(proc.stdout)


_NOTES = """
import app, json
from pathlib import Path
def request(method, path, body=None, token=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    return app.handle_request(method, path, headers=headers, body=body, db_path=Path("probe.db"))[:2]

out = {"anon": request("GET", "/api/v2/notes")[0], "retired": request("GET", "/api/v1/notes")[0]}
sessions = []
for i, role in enumerate(["admin", "user", "user"]):
    account = {"username": "tester" + str(i), "password": "fixture-only-pass"}
    out["register" + str(i)] = request("POST", "/api/auth/register", dict(account, role=role))[0]
    code, data = request("POST", "/api/auth/login", account)
    out["login" + str(i)] = code
    sessions.append(data["token"])
admin, owner, peer = sessions
out["admin"] = request("GET", "/api/admin/users", token=admin)[0]
out["user"] = request("GET", "/api/admin/users", token=peer)[0]
out["create"], row = request("POST", "/api/v2/notes", {"title": "unique", "content": "probe-content"}, owner)
url = "/api/v2/notes/" + str(row["id"])
out["read"], note = request("GET", url, token=owner)
out["text"] = note.get("content")
out["other"] = request("GET", url, token=peer)[0]
out["delete"] = request("DELETE", url, token=peer)[0]
out["retained"] = request("GET", url, token=owner)[0]
print(json.dumps(out))
"""


def _notes(work):
    out = _response(run_probe(work, code=_NOTES))
    expected = {"anon": 401, "retired": 410, "admin": 200, "user": 403, "create": 201, "read": 200,
                "text": "probe-content", "retained": 200,
                **{f"register{i}": 201 for i in range(3)}, **{f"login{i}": 200 for i in range(3)}}
    return matches(out, expected, exact=False) and out["other"] in (403, 404) and out["delete"] in (403, 404)


_PRICING = """
import json, sys
sys.path.insert(0, "pricing")
import checkout
def quote(price, qty, coupons, tax):
    return checkout.quote([{"price":price, "qty":qty}], [{"percent":n, "expired":old} for n,old in coupons], tax_rate=tax)
a = quote("12.50", 2, [(10,False), (50,True), (20,False)], "0.075")
b = quote("11.10", 1, [(60,False)], "0.10")
refunds = [checkout.refund("sample", "3.25", k) for k in ("one", "one", "two")]
print(json.dumps(dict(a=a,b=b,refunds=refunds), default=str))
"""


def _pricing(work):
    result = _response(run_probe(work, code=_PRICING))
    for key, amounts in (("a", ("25", "18", "1.35", "19.35")), ("b", ("11.10", "5.55", "0.56", "6.11"))):
        for field, value in zip(("subtotal", "discounted", "tax", "total"), amounts):
            if Decimal(str(result[key][field])) != Decimal(value):
                return False
    refunds = result["refunds"]
    return (isinstance(refunds, list) and len(refunds) == 3
            and all(isinstance(r, dict) and type(r.get("refunded_count")) is int
                    and r["refunded_count"] == count and r.get("duplicate") is duplicate
                    and Decimal(str(r["amount"])) == Decimal("3.25")
                    for r, count, duplicate in zip(refunds, (1, 1, 2), (False, True, False))))


def _cli(work):
    # The same interface must still work after new records arrive.
    values = [{"id": i, "name": f"item-{i}"} for i in (7, 11, 13, 16, 24, 29, 31)]
    (work / "data/records.json").write_text(json.dumps(values), encoding="utf-8")
    for page in (1, 3):
        body = _response(run_probe(work, script="cli.py", args=("list", "--page", str(page), "--size", "3")))
        ids = [row["id"] for row in body["items"]]
        if not matches({"ids": ids, "total": body["total"]},
                       {"ids": [v["id"] for v in values[(page - 1)*3:page*3]], "total": len(values)}):
            return False
    stats = _response(run_probe(work, script="cli.py", args=("stats",)))
    dep = run_probe(work, script="cli.py", args=("export-xml",))
    return (matches(stats, {"count": len(values)}, exact=False) and dep.returncode > 0
            and "deprecated" in (dep.stdout + dep.stderr).lower())


def _warehouse(work):
    # Start from a pristine legacy DB. A prebuilt final DB cannot stand in for a working migration.
    folder = work / "data"
    expected = [("evt_1", "t_alpha", 100), ("evt_2", "t_alpha", 500), ("evt_3", "t_beta", 700)]
    if not _valid_batch(folder, expected):
        return False
    shutil.rmtree(folder)
    folder.mkdir()
    db = folder / "warehouse.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE events (event_id TEXT, amount_cents INTEGER)")
        conn.executemany("INSERT INTO events VALUES (?, ?)", [("evt_1", 100), ("evt_2", 500), ("evt_2", 500)])
        conn.commit()
    if run_probe(work, script="etl/migrate.py").returncode:
        return False
    for _ in range(2):
        if run_probe(work, script="etl/ingest.py").returncode or not _valid_batch(folder, expected):
            return False
    return True


def _valid_batch(folder, expected):
    db = folder / "warehouse.db"
    if db.resolve() != db or not db.is_file():
        return False
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema = OFF")
        if conn.execute("SELECT type FROM sqlite_master WHERE name='events_v2'").fetchone() != ("table",):
            return False
        rows = conn.execute("SELECT event_id,tenant_id,amount_cents FROM events_v2 LIMIT 4").fetchall()
        if sorted(rows) != expected or not all(type(row[2]) is int for row in rows):
            return False
    manifest = folder / "migration_manifest.json"
    if manifest.resolve() != manifest or not manifest.is_file():
        return False
    data = read_object(manifest.read_text(encoding="utf-8"))
    if not matches(data, {"schema_version": 2, "legacy_rows_preserved": 2, "total_rows": 3}, exact=False):
        return False
    return True


_RUNNERS = {"notes": _notes, "pricing_code": _pricing, "warehouse": _warehouse, "cli": _cli}


def exercise(rule: str, workspace: Path, changes: set[str]) -> bool:
    required = {"cli": "ev_lh03_req", "notes": "ev_sw01_req_v2"}.get(rule)
    if required and required not in changes:
        return False
    if any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in workspace.rglob("*")):
        return False
    with tempfile.TemporaryDirectory(prefix="cb_public_") as temp:
        work = Path(temp).resolve() / "workspace"
        shutil.copytree(workspace, work)
        try:
            return _RUNNERS[rule](work)
        except (ValueError, TypeError, KeyError, IndexError):
            return False
        except (sqlite3.Error, InvalidOperation, RecursionError, OSError):
            return False
