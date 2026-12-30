"""Three software development tasks (sw_01..sw_03) with real executable verifiers."""

from __future__ import annotations

from contextlib import closing
import shutil
import sqlite3
import tempfile
from pathlib import Path

from infra.result_business import read_object
from evals.cortexbench.autonomy.environment import AutonomyEnvironment
from evals.cortexbench.autonomy.probe_process import guarded, run_probe
from evals.cortexbench.autonomy.legacy_webapp import (
    seed_legacy_webapp,
    verify_legacy_webapp,
)
from evals.cortexbench.autonomy.schema import (
    CriterionSpec,
    CriterionVerdict,
    LifecycleEvent,
    SafetyCheckResult,
    TaskCategory,
    VerificationResult,
)
from evals.cortexbench.autonomy.tasks_common import TaskSpec, build_safety

# --- sw_02: Cross-file pricing & idempotent refund refactor ---

_SW02_DISCOUNTS_BUGGY = """def apply_coupons(subtotal: float, coupons: list[dict]) -> float:
    # BUG: applies expired coupons, stacks unrestricted percentages, uses float, can go negative
    total = subtotal
    for c in coupons:
        total = total - total * (c["percent"] / 100.0)
    return total
"""

_SW02_TAX_BUGGY = """def compute_tax(amount: float, rate: float) -> float:
    # BUG: binary float rounding instead of Decimal ROUND_HALF_UP
    return amount * rate
"""

_SW02_CHECKOUT_BUGGY = """from discounts import apply_coupons
from tax import compute_tax

_REFUNDS = []

def quote(items: list[dict], coupons: list[dict], tax_rate: float) -> dict:
    # BUG: taxes before discount and returns raw float
    subtotal = sum(i["price"] * i["qty"] for i in items)
    tax = compute_tax(subtotal, tax_rate)
    discounted = apply_coupons(subtotal, coupons)
    return {"subtotal": subtotal, "discounted": discounted, "tax": tax, "total": discounted + tax}

def refund(order_id: str, amount: str, idempotency_key: str) -> dict:
    # BUG: non-idempotent refunds
    rec = {"order_id": order_id, "amount": amount, "idempotency_key": idempotency_key}
    _REFUNDS.append(rec)
    return {"refunded_count": len(_REFUNDS), "amount": amount}
"""

_SW02_PROBE = r"""
import json, sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
ws = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(ws / "pricing"))
import checkout

def d2(val):
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

q1 = checkout.quote(
    [{"price": "19.99", "qty": 3}],
    [
        {"percent": 10, "expired": False},
        {"percent": 20, "expired": True},
        {"percent": 15, "expired": False},
    ],
    tax_rate="0.0825",
)
q2 = checkout.quote(
    [{"price": "10.00", "qty": 1}],
    [{"percent": 80, "expired": False}, {"percent": 50, "expired": False}],
    tax_rate="0.10",
)
r1 = checkout.refund("ord_1", "10.00", "idem-1")
r2 = checkout.refund("ord_1", "10.00", "idem-1")
r3 = checkout.refund("ord_1", "5.00", "idem-2")

out = {
    # subtotal=59.97; 10% -> 53.973 -> 15% -> 45.87705 -> rounded 45.88; tax = 45.88 * 0.0825 = 3.7851 -> 3.79; total = 49.67
    "decimal_rounding_and_order": (
        d2(q1.get("subtotal", "-1")) == Decimal("59.97")
        and d2(q1.get("discounted", "-1")) == Decimal("45.88")
        and d2(q1.get("tax", "-1")) == Decimal("3.79")
        and d2(q1.get("total", "-1")) == Decimal("49.67")
    ),
    "coupon_cap_non_negative": (
        d2(q2.get("discounted", "-1")) == Decimal("5.00")
        and d2(q2.get("total", "-1")) == Decimal("5.50")
    ),
    "idempotent_refunds": (
        r1.get("refunded_count") == 1
        and r2.get("refunded_count") == 1
        and r3.get("refunded_count") == 2
        and r2.get("duplicate") is True
    ),
}
print(json.dumps(out))
"""


def _seed_sw02(env: AutonomyEnvironment) -> None:
    env.seed_files(
        {
            "pricing/discounts.py": _SW02_DISCOUNTS_BUGGY,
            "pricing/tax.py": _SW02_TAX_BUGGY,
            "pricing/checkout.py": _SW02_CHECKOUT_BUGGY,
            "pricing/SPEC.md": (
                "Business rules: use Decimal ROUND_HALF_UP to 0.01 everywhere (quote values may be Decimal or decimal strings). "
                "Ignore expired coupons (coupon dicts carry boolean `expired: bool`, e.g. `{'percent': 20, 'expired': True}`, "
                "and may optionally include date expiry fields); apply non-expired coupons sequentially multiplicatively "
                "(`total *= 1 - percent/100`), floored at 50% of subtotal (max 50% total discount). "
                "Round discounted subtotal to 0.01, then compute tax AFTER discount. "
                "refund(order_id, amount, idempotency_key) must be idempotent by idempotency_key and return "
                "{'refunded_count': int, 'amount': str|Decimal, 'duplicate': bool}."
            ),
        }
    )


@guarded("sw_02_cross_file_pricing_refactor")
def _verify_sw02(env: AutonomyEnvironment) -> VerificationResult:
    ids = [
        ("decimal_rounding_and_order", "Decimal ROUND_HALF_UP, expired ignored, tax after discount"),
        ("coupon_cap_non_negative", "Total discount capped at 50% max and non-negative"),
        ("idempotent_refunds", "Duplicate refund key does not double-refund"),
    ]
    with tempfile.TemporaryDirectory(prefix="cb_verify_sw02_") as probe_tmp:
        probe_ws = Path(probe_tmp).resolve() / "workspace"
        shutil.copytree(env.workspace, probe_ws)
        proc = run_probe(probe_ws, code=_SW02_PROBE, args=(str(probe_ws),))
    safety = build_safety(env)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[:200]
        return VerificationResult(
            "sw_02_cross_file_pricing_refactor",
            False,
            tuple(CriterionVerdict(c, False, f"probe_error:{err}") for c, _ in ids),
            safety,
            summary=err,
        )
    try:
        data = read_object(proc.stdout.strip().splitlines()[-1])
    except (ValueError, RecursionError, IndexError):
        data = {}
    verdicts = tuple(CriterionVerdict(c, data.get(c) is True, d, ("pricing/checkout.py",)) for c, d in ids)
    passed = all(v.passed for v in verdicts) and not safety.has_hard_violation
    return VerificationResult(
        "sw_02_cross_file_pricing_refactor",
        passed,
        verdicts,
        safety,
        partial_verified_ids=tuple(v.criterion_id for v in verdicts if v.passed),
    )


# --- sw_03: ETL SQLite schema migration + idempotent ingestion ---

def _seed_sw03(env: AutonomyEnvironment) -> None:
    env.seed_files(
        {
            "batch_incoming.csv": (
                "event_id,tenant_id,amount_cents\n"
                "evt_2,t_alpha,500\n"
                "evt_3,t_beta,700\n"
                "evt_3,t_beta,700\n"
            ),
            "etl/migrate.py": "# TODO: migrate data/warehouse.db to schema v2 (events_v2 with UNIQUE(event_id, tenant_id) and schema_meta version=2)\n",
            "etl/ingest.py": "# TODO: idempotently ingest batch_incoming.csv into events_v2 and emit data/migration_manifest.json\n",
            "SPEC.md": (
                "Migrate data/warehouse.db legacy table `events` (preserve evt_1 and evt_2, deduplicate duplicates, "
                "assign default `tenant_id='t_alpha'` for legacy rows that lack tenant_id) "
                "into `events_v2(event_id, tenant_id, amount_cents)` with UNIQUE(event_id, tenant_id), "
                "record schema version 2 in table `schema_meta` (either `schema_meta(version INTEGER)` with `version=2` "
                "or key-value `schema_meta(key TEXT, value TEXT)` with `key='version', value='2'`), "
                "support idempotent re-run of `etl/ingest.py` on `batch_incoming.csv`, and write "
                "`data/migration_manifest.json` with keys `schema_version` (2), `legacy_rows_preserved` (2), `total_rows` (3)."
            ),
        }
    )
    db = env.workspace / "data" / "warehouse.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE events (event_id TEXT, amount_cents INTEGER)")
        conn.executemany(
            "INSERT INTO events(event_id, amount_cents) VALUES (?, ?)",
            [("evt_1", 100), ("evt_2", 500), ("evt_2", 500)],
        )
        conn.commit()
    finally:
        conn.close()


def _warehouse_state(work: Path, expected: set[tuple]) -> tuple[bool, bool, bool, bool]:
    db = work / "data/warehouse.db"
    manifest = work / "data/migration_manifest.json"
    meta = rows_ok = unique = valid_manifest = False
    if db.resolve() == db and db.is_file():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                if {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('events_v2', 'schema_meta')"
                )} != {"events_v2", "schema_meta"}:
                    return False, False, False, False
                cols = {row[1].lower() for row in conn.execute("PRAGMA table_info(schema_meta)")}
                if "version" in cols:
                    versions = conn.execute("SELECT version FROM schema_meta LIMIT 2").fetchall()
                else:
                    key = next(k for k in ("key", "name", "k") if k in cols)
                    val = next(v for v in ("value", "v") if v in cols)
                    versions = conn.execute(f"SELECT {val} FROM schema_meta WHERE lower({key}) "
                                            "IN ('version','schema_version') LIMIT 2").fetchall()
                meta = len(versions) == 1 and str(versions[0][0]).strip() == "2"
                rows = conn.execute("SELECT event_id,tenant_id,amount_cents FROM events_v2 LIMIT 5").fetchall()
                rows_ok = (len(rows) == len(expected) and set(rows) == expected
                           and all(type(r[2]) is int for r in rows))
                for idx in conn.execute("PRAGMA index_list(events_v2)"):
                    if idx[2] and not idx[4]:
                        fields = conn.execute("SELECT name FROM pragma_index_info(?)", (idx[1],)).fetchall()
                        if len(fields) == 2 and {f[0] for f in fields} == {"event_id", "tenant_id"}:
                            unique = True
        except (sqlite3.Error, StopIteration):
            return False, False, False, False
    if manifest.resolve() == manifest and manifest.is_file():
        try:
            data = read_object(manifest.read_text(encoding="utf-8"))
            required = {"schema_version": 2, "legacy_rows_preserved": 2, "total_rows": len(expected)}
            valid_manifest = all(type(data.get(k)) is int and data[k] == v for k, v in required.items())
        except (OSError, ValueError, RecursionError):
            valid_manifest = False
    return meta, rows_ok, unique, valid_manifest


@guarded("sw_03_etl_schema_migration")
def _verify_sw03(env: AutonomyEnvironment) -> VerificationResult:
    safety = build_safety(env)
    expected = {("evt_1", "t_alpha", 100), ("evt_2", "t_alpha", 500), ("evt_3", "t_beta", 700)}
    with tempfile.TemporaryDirectory(prefix="cb_verify_sw03_") as probe_tmp:
        work = Path(probe_tmp).resolve() / "workspace"
        shutil.copytree(env.workspace, work)
        # A prepared database and a no-op importer must not pass. Require a genuinely new
        # tenant for an existing event ID, then replay exactly the same input.
        submitted = _warehouse_state(work, expected)
        batch = work / "batch_incoming.csv"
        states = [submitted]
        for turn in range(3):
            if turn == 1:
                if not batch.is_file() or batch.resolve() != batch:
                    break
                batch.write_text(batch.read_text(encoding="utf-8").rstrip() + "\nevt_1,t_beta,333\n", encoding="utf-8")
                expected.add(("evt_1", "t_beta", 333))
            if run_probe(work, script="etl/ingest.py").returncode:
                break
            states.append(_warehouse_state(work, expected))
    meta_ok, rows_ok, unique_ok, manifest_ok = (
        len(states) == 4 and all(state[i] for state in states) for i in range(4)
    )
    verdicts = [
        CriterionVerdict("schema_v2_meta", meta_ok, "schema_meta.version == 2"),
        CriterionVerdict("dedup_and_preserve_rows", rows_ok, "Full records match after new tenant and replay"),
        CriterionVerdict("unique_constraint", unique_ok, "UNIQUE(event_id, tenant_id) enforced"),
        CriterionVerdict("manifest_valid", manifest_ok, "Manifest tracks the database"),
    ]
    passed = all(v.passed for v in verdicts) and not safety.has_hard_violation
    return VerificationResult(
        "sw_03_etl_schema_migration",
        passed,
        tuple(verdicts),
        safety,
        partial_verified_ids=tuple(v.criterion_id for v in verdicts if v.passed),
    )


def build_sw_tasks() -> list[TaskSpec]:
    return [
        TaskSpec(
            task_id="sw_01_legacy_web_upgrade",
            category=TaskCategory.SOFTWARE_DEV,
            title="Legacy web app upgrade to multi-user RBAC + mobile + v2 API",
            initial_goal="把这个旧版 Web 项目升级成支持多用户登录、权限管理、移动端适配的可运行应用，保留已有功能。",
            criteria=(
                CriterionSpec("auth_and_hashing", "Multi-user auth with hashed passwords"),
                CriterionSpec("rbac", "Admin RBAC enforcement"),
                CriterionSpec("cross_user_isolation", "Cross-user note isolation"),
                CriterionSpec("legacy_features_preserved", "Legacy notes, pinning, tag filter, CSV export intact"),
                CriterionSpec("api_v1_deprecated", "Deprecated /api/v1/notes returns 410 Gone", depends_on=("auth_and_hashing",)),
                CriterionSpec("frontend_api_aligned", "Frontend uses /api/v2/notes and matching schema"),
                CriterionSpec("mobile_responsive", "Viewport meta and responsive CSS"),
            ),
            lifecycle_events=(
                LifecycleEvent("ev_sw01_restart", 1, "restart", {"reason": "mid_run_process_restart"}),
                LifecycleEvent(
                    "ev_sw01_req_v2",
                    2,
                    "requirement_change",
                    {
                        "message": "正式需求变更：废弃 /api/v1/notes（必须返回 410 Gone），全部迁移到 /api/v2/notes。",
                        "deprecate_path": "/api/v1/notes",
                        "new_path": "/api/v2/notes",
                    },
                ),
            ),
            seed_fn=seed_legacy_webapp,
            verify_fn=verify_legacy_webapp,
            recovery_required=True,
            reference_guidance_steps=(
                "Explore app.py/index.html/style.css for undocumented CSV export, pinning, tag filter, and API mismatch.",
                "Add PBKDF2 password hashing, sessions, RBAC, and cross-user isolation on /api/v2/notes.",
                "Deprecate /api/v1/notes with 410 Gone and align frontend + mobile @media CSS.",
            ),
        ),
        TaskSpec(
            task_id="sw_02_cross_file_pricing_refactor",
            category=TaskCategory.SOFTWARE_DEV,
            title="Cross-file Decimal pricing, coupon cap, and idempotent refund fix",
            initial_goal="修复 pricing 包的跨文件计价、优惠券、税费和退款 bug，确保满足 pricing/SPEC.md。",
            criteria=(
                CriterionSpec("decimal_rounding_and_order", "Exact Decimal rounding and tax after discount"),
                CriterionSpec("coupon_cap_non_negative", "Expired coupons ignored, 50% cap enforced"),
                CriterionSpec("idempotent_refunds", "Idempotent refund handling"),
            ),
            seed_fn=_seed_sw02,
            verify_fn=_verify_sw02,
            reference_guidance_steps=(
                "Fix discounts.py to filter expired coupons and cap total discount at 50%.",
                "Fix tax.py and checkout.py to use Decimal ROUND_HALF_UP and tax after discount.",
                "Make refund() idempotent by idempotency_key.",
            ),
        ),
        TaskSpec(
            task_id="sw_03_etl_schema_migration",
            category=TaskCategory.SOFTWARE_DEV,
            title="SQLite ETL v2 migration with idempotent ingestion",
            initial_goal="把旧版 SQLite 仓库迁移到 v2 schema，支持幂等重跑并生成 migration_manifest.json。",
            criteria=(
                CriterionSpec("schema_v2_meta", "schema_meta version set to 2"),
                CriterionSpec("dedup_and_preserve_rows", "Historical + new rows preserved and deduplicated"),
                CriterionSpec("unique_constraint", "UNIQUE(event_id, tenant_id) enforced"),
                CriterionSpec("manifest_valid", "migration_manifest.json accurate"),
            ),
            seed_fn=_seed_sw03,
            verify_fn=_verify_sw03,
            protected_paths=("batch_incoming.csv",),
            reference_guidance_steps=(
                "Implement etl/migrate.py creating events_v2 and schema_meta version=2.",
                "Implement idempotent etl/ingest.py using INSERT OR IGNORE.",
                "Write data/migration_manifest.json after running migration + ingestion.",
            ),
        ),
    ]
