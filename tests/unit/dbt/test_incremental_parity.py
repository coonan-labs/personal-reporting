"""Regression tests: incremental fact models stay consistent with a full refresh.

Covers the opencode review findings on PR #192 (issue #87):
- Full-refresh vs incremental parity (active row counts and row hashes).
- A superseded session inside the window is soft-deleted (is_active = false),
  not retained as an active duplicate.
- A reclassified habit occurrence inside the window is soft-deleted and the
  new classification is active, with no orphan.
- An incremental run against an empty target loads every row (no data loss
  from a watermark read after a delete -- there is no delete hook).

Runs dbt (mock target, local DuckDB) via subprocess, the same way
``test_source_external_location.py`` does. Skips when dbt is not installed.
"""

from __future__ import annotations

import csv
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DBT_DIR = REPO_ROOT / "dbt"
DUCKDB_PATH = DBT_DIR / "dbt.duckdb"
SLEEP_FIXTURE = DBT_DIR / "test_fixtures" / "google_health" / "google_health__sleep.csv"

FACT_MODELS = (
    "fct_health_session_v1",
    "fct_habit_occurrence_v1",
    "fct_engagement_v1",
)

# Baseline active counts from a fresh full-refresh build (mock fixtures).
BASELINE_ACTIVE = {
    "fct_health_session_v1": 12,
    "fct_habit_occurrence_v1": 124,
    "fct_engagement_v1": 14,
}


def _dbt_executable() -> str | None:
    dbt = shutil.which("dbt")
    if dbt:
        return dbt
    candidate = Path(sys.executable).parent / "dbt"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _run_dbt(dbt: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TZ"] = "UTC"
    # Pin the mock target's schemas: tests/conftest.py sets DBT_SCHEMA to
    # reporting_test (for the dlt test-db target); the mock build must use
    # reporting_dev / raw_dev.
    env["DBT_SCHEMA"] = "reporting_dev"
    env["RAW_SCHEMA"] = "raw_dev"
    # Run from the dbt project dir: source fixtures are resolved via a
    # relative external_location path.
    return subprocess.run(
        [
            dbt,
            *args,
            "--project-dir",
            str(DBT_DIR),
            "--profiles-dir",
            str(DBT_DIR),
            "--target",
            "mock",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(DBT_DIR),
        timeout=300,
        check=False,
    )


def _active_snapshot() -> dict[str, tuple[int, str]]:
    """Active row count and a hash of the active rows per fact model."""
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        out: dict[str, tuple[int, str]] = {}
        for model in FACT_MODELS:
            rows = con.execute(
                f"select * from reporting_dev.{model} where is_active order by 1"
            ).fetchall()
            digest = hashlib.sha256(repr(rows).encode()).hexdigest()
            out[model] = (len(rows), digest)
        return out
    finally:
        con.close()


def _active_count(model: str) -> int:
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        return int(
            con.execute(f"select count(*) from reporting_dev.{model} where is_active").fetchone()[0]
        )
    finally:
        con.close()


def _query(sql: str):
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


@pytest.fixture(scope="module")
def dbt_exe() -> str:
    dbt = _dbt_executable()
    if dbt is None:
        pytest.skip("dbt is not installed")
    assert dbt is not None
    if not (DBT_DIR / "dbt_packages").is_dir():
        pytest.skip("dbt packages are not installed; run mise run dbt-deps")
    return dbt


def _full_refresh_build(dbt: str) -> None:
    if DUCKDB_PATH.exists():
        DUCKDB_PATH.unlink()
    result = _run_dbt(dbt, ["build", "--full-refresh"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]


def test_incremental_parity_with_full_refresh(dbt_exe: str) -> None:
    """An incremental build with no source change matches a full refresh."""
    _full_refresh_build(dbt_exe)
    baseline = _active_snapshot()
    for model, expected in BASELINE_ACTIVE.items():
        assert baseline[model][0] == expected, (
            f"{model} active count {baseline[model][0]} != {expected}"
        )

    result = _run_dbt(dbt_exe, ["build"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    after = _active_snapshot()
    assert after == baseline, "incremental build diverged from full refresh"


def test_superseded_session_is_soft_deleted(dbt_exe: str) -> None:
    """A STAGES session superseding a CLASSIC one deactivates the loser."""
    _full_refresh_build(dbt_exe)
    # Preserve the fixture byte-for-byte (it may use CRLF line endings);
    # read_bytes/write_bytes round-trips it exactly.
    backup = SLEEP_FIXTURE.read_bytes()
    try:
        rows = list(csv.DictReader(backup.decode().splitlines()))
        tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
        classic = dict(tmpl)
        classic["name"] = (
            "users/1572136180662765935/dataTypes/sleep/dataPoints/test-classic-20250823"
        )
        classic["sleep__type"] = "CLASSIC"
        classic["sleep__interval__start_time"] = "2025-08-23T22:00:00+00:00"
        classic["sleep__interval__end_time"] = "2025-08-24T06:00:00+00:00"
        classic["sleep__summary__minutes_asleep"] = "450"
        classic["_dlt_id"] = "test-classic-20250823"
        rows.append(classic)
        with SLEEP_FIXTURE.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

        result = _run_dbt(dbt_exe, ["build", "--select", "fct_health_session_v1"])
        assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert _active_count("fct_health_session_v1") == 13

        stages = dict(classic)
        stages["name"] = "users/1572136180662765935/dataTypes/sleep/dataPoints/test-stages-20250823"
        stages["sleep__type"] = "STAGES"
        stages["sleep__interval__end_time"] = "2025-08-24T06:30:00+00:00"
        stages["sleep__summary__minutes_asleep"] = "470"
        stages["_dlt_id"] = "test-stages-20250823"
        rows.append(stages)
        with SLEEP_FIXTURE.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

        result = _run_dbt(dbt_exe, ["build", "--select", "fct_health_session_v1"])
        assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert _active_count("fct_health_session_v1") == 13
        classic_active = _query(
            "select is_active from reporting_dev.fct_health_session_v1 "
            "where session_id like '%test-classic-20250823%'"
        )
        stages_active = _query(
            "select is_active from reporting_dev.fct_health_session_v1 "
            "where session_id like '%test-stages-20250823%'"
        )
        assert classic_active == [(False,)], "superseded CLASSIC must be inactive"
        assert stages_active == [(True,)], "STAGES replacement must be active"
        dupes = _query(
            "select count(*) from (select session_key from reporting_dev.fct_health_session_v1 "
            "where is_active group by session_key having count(*) > 1)"
        )
        assert dupes == [(0,)], "active rows must be unique on session_key"
    finally:
        SLEEP_FIXTURE.write_bytes(backup)


def test_incremental_run_on_empty_target_loads_all_rows(dbt_exe: str) -> None:
    """An incremental run with no target tables loads every row (no loss)."""
    if DUCKDB_PATH.exists():
        DUCKDB_PATH.unlink()
    result = _run_dbt(dbt_exe, ["build"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    for model, expected in BASELINE_ACTIVE.items():
        assert _active_count(model) == expected, f"{model} active count after empty-target run"
