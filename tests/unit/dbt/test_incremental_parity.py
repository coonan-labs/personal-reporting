"""Regression tests: incremental fact models stay consistent with a full refresh.

Covers the opencode review findings on PR #192 (issue #87):
- Full-refresh vs incremental parity (active row counts and row hashes).
- A superseded session inside the window is soft-deleted (is_active = false),
  not retained as an active duplicate.
- An incremental run against existing-but-empty fact tables loads every row
  (an empty target yields an unbounded window, not the last 7 days).
- Rollout: fact tables predating the is_active column are migrated to active
  by an incremental run, with no NULL is_active left behind.
- Backfill: a brand-new source row dated older than the window is still
  loaded (a late-arriving backfill is not silently absent until the monthly
  full refresh).
- A source row whose event date moves out of the window is not falsely
  soft-deleted (it stays active with its stale date until the monthly full
  refresh).

Marked ``dbt``: these are slow integration tests that run dbt builds, so
they are excluded from the default ``mise run test`` task (``-m "not dbt"``)
and run explicitly in test-transforms.yml. Each test runs in an isolated
copy of the dbt project (a tmp dir), so it never touches the shared
``dbt/dbt.duckdb`` or the checked-in fixtures.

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
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest

pytestmark = pytest.mark.dbt

REPO_ROOT = Path(__file__).resolve().parents[3]
DBT_DIR = REPO_ROOT / "dbt"

FACT_MODELS = (
    "fct_health_session_v1",
    "fct_habit_occurrence_v1",
    "fct_engagement_v1",
)

# Grain key per fact, used to order snapshots deterministically (ordering by
# column position would break if a model's column order ever changed).
FACT_KEYS = {
    "fct_health_session_v1": "session_key",
    "fct_habit_occurrence_v1": "habit_occurrence_key",
    "fct_engagement_v1": "engagement_key",
}


def _dbt_executable() -> str | None:
    dbt = shutil.which("dbt")
    if dbt:
        return dbt
    candidate = Path(sys.executable).parent / "dbt"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _copy_dbt_project(tmp_path: Path) -> Path:
    """Copy the dbt project to a tmp dir (isolated DuckDB + fixtures)."""
    dest = tmp_path / "dbt"
    shutil.copytree(
        DBT_DIR,
        dest,
        ignore=shutil.ignore_patterns(
            "target", "dbt.duckdb", "*.duckdb", "logs", "__pycache__", "dbt_packages"
        ),
    )
    # dbt_packages is large; symlink it instead of copying.
    if (DBT_DIR / "dbt_packages").is_dir():
        os.symlink(DBT_DIR / "dbt_packages", dest / "dbt_packages")
    return dest


@pytest.fixture
def dbt_project(tmp_path: Path) -> Path:
    """An isolated copy of the dbt project (temp DuckDB + temp fixtures)."""
    return _copy_dbt_project(tmp_path)


def _duckdb_path(project_dir: Path) -> Path:
    return project_dir / "dbt.duckdb"


def _sleep_fixture(project_dir: Path) -> Path:
    return project_dir / "test_fixtures" / "google_health" / "google_health__sleep.csv"


def _run_dbt(dbt: str, project_dir: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TZ"] = "UTC"
    # Pin the mock target's schemas: tests/conftest.py sets DBT_SCHEMA to
    # reporting_test (for the dlt test-db target); the mock build must use
    # reporting_dev / raw_dev.
    env["DBT_SCHEMA"] = "reporting_dev"
    env["RAW_SCHEMA"] = "raw_dev"
    # Run from the (temp) dbt project dir: source fixtures are resolved via
    # a relative external_location path, and the mock DuckDB file is created
    # there, so nothing shared is touched.
    return subprocess.run(
        [
            dbt,
            *args,
            "--project-dir",
            str(project_dir),
            "--profiles-dir",
            str(project_dir),
            "--target",
            "mock",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(project_dir),
        timeout=300,
        check=False,
    )


def _active_snapshot(duckdb_path: Path) -> dict[str, tuple[int, str]]:
    """Active row count and a hash of the active rows per fact model."""
    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        out: dict[str, tuple[int, str]] = {}
        for model in FACT_MODELS:
            rows = con.execute(
                f"select * from reporting_dev.{model} where is_active order by {FACT_KEYS[model]}"
            ).fetchall()
            digest = hashlib.sha256(repr(rows).encode()).hexdigest()
            out[model] = (len(rows), digest)
        return out
    finally:
        con.close()


def _active_count(duckdb_path: Path, model: str) -> int:
    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        return int(
            con.execute(f"select count(*) from reporting_dev.{model} where is_active").fetchone()[0]
        )
    finally:
        con.close()


def _query(duckdb_path: Path, sql: str):
    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _execute(duckdb_path: Path, sql: str) -> None:
    con = duckdb.connect(str(duckdb_path))
    try:
        con.execute(sql)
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


def _full_refresh_build(dbt: str, project_dir: Path) -> None:
    result = _run_dbt(dbt, project_dir, ["build", "--full-refresh"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]


def test_incremental_parity_with_full_refresh(dbt_exe: str, dbt_project: Path) -> None:
    """An incremental build with no source change matches a full refresh."""
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline = _active_snapshot(duckdb_path)

    result = _run_dbt(dbt_exe, dbt_project, ["build"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    after = _active_snapshot(duckdb_path)
    assert after == baseline, "incremental build diverged from full refresh"


def test_superseded_session_is_soft_deleted(dbt_exe: str, dbt_project: Path) -> None:
    """A STAGES session superseding a CLASSIC one deactivates the loser."""
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_health_session_v1")

    # The fixture here is the temp copy, so mutating it is safe (no restore).
    # Dates are relative to today (yesterday's night), never hardcoded: the
    # model excludes date_key > current_date, so a fixed past date would
    # break if the test ever ran with a clock before it.
    fixture = _sleep_fixture(dbt_project)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
    night = date.today() - timedelta(days=1)
    night_str = night.strftime("%Y%m%d")
    classic = dict(tmpl)
    classic["name"] = (
        f"users/1572136180662765935/dataTypes/sleep/dataPoints/test-classic-{night_str}"
    )
    classic["sleep__type"] = "CLASSIC"
    classic["sleep__interval__start_time"] = f"{night.isoformat()}T22:00:00+00:00"
    classic["sleep__interval__end_time"] = (
        f"{(night + timedelta(days=1)).isoformat()}T06:00:00+00:00"
    )
    classic["sleep__summary__minutes_asleep"] = "450"
    classic["_dlt_id"] = f"test-classic-{night_str}"
    rows.append(classic)
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1

    stages = dict(classic)
    stages["name"] = f"users/1572136180662765935/dataTypes/sleep/dataPoints/test-stages-{night_str}"
    stages["sleep__type"] = "STAGES"
    stages["sleep__interval__end_time"] = (
        f"{(night + timedelta(days=1)).isoformat()}T06:30:00+00:00"
    )
    stages["sleep__summary__minutes_asleep"] = "470"
    stages["_dlt_id"] = f"test-stages-{night_str}"
    rows.append(stages)
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1
    classic_active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        f"where session_id like '%test-classic-{night_str}%'",
    )
    stages_active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        f"where session_id like '%test-stages-{night_str}%'",
    )
    assert classic_active == [(False,)], "superseded CLASSIC must be inactive"
    assert stages_active == [(True,)], "STAGES replacement must be active"
    dupes = _query(
        duckdb_path,
        "select count(*) from (select session_key from reporting_dev.fct_health_session_v1 "
        "where is_active group by session_key having count(*) > 1)",
    )
    assert dupes == [(0,)], "active rows must be unique on session_key"


def test_backfilled_old_session_is_loaded(dbt_exe: str, dbt_project: Path) -> None:
    """A brand-new source row dated older than the window is still loaded.

    Regression for rev-4 finding #1: before the backfill fix, a late-arriving
    event dated more than 7-8 days before the current max was silently absent
    until the monthly full refresh. A source row not yet in the target must be
    loaded regardless of its event date.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_health_session_v1")

    # Add a new sleep session dated well before the window (2025-01-15).
    fixture = _sleep_fixture(dbt_project)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
    backfill = dict(tmpl)
    backfill["name"] = "users/1572136180662765935/dataTypes/sleep/dataPoints/test-backfill-20250115"
    backfill["sleep__type"] = "STAGES"
    backfill["sleep__interval__start_time"] = "2025-01-15T22:00:00+00:00"
    backfill["sleep__interval__end_time"] = "2025-01-16T06:00:00+00:00"
    backfill["sleep__summary__minutes_asleep"] = "440"
    backfill["_dlt_id"] = "test-backfill-20250115"
    rows.append(backfill)
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1
    active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        "where session_id like '%test-backfill-20250115%'",
    )
    assert active == [(True,)], "backfilled old session must be loaded and active"


def test_source_row_moving_out_of_window_stays_active(dbt_exe: str, dbt_project: Path) -> None:
    """A source row whose date moves out of the window is not soft-deleted.

    Regression for rev-4 finding #2: before the fix, the deactivated branch
    compared against the windowed source, so a still-present source row that
    moved out of the window falsely deactivated its target row. The target
    row must stay active (with its stale date) until the monthly full refresh.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_health_session_v1")

    # Add a new session dated yesterday, then move its date far into the past.
    fixture = _sleep_fixture(dbt_project)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
    night = date.today() - timedelta(days=1)
    night_str = night.strftime("%Y%m%d")
    moved = dict(tmpl)
    moved["name"] = f"users/1572136180662765935/dataTypes/sleep/dataPoints/test-moved-{night_str}"
    moved["sleep__type"] = "STAGES"
    moved["sleep__interval__start_time"] = f"{night.isoformat()}T22:00:00+00:00"
    moved["sleep__interval__end_time"] = f"{(night + timedelta(days=1)).isoformat()}T06:00:00+00:00"
    moved["sleep__summary__minutes_asleep"] = "430"
    moved["_dlt_id"] = f"test-moved-{night_str}"
    rows.append(moved)
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1

    # Move the session's date far into the past (outside the window).
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    for r in rows:
        if f"test-moved-{night_str}" in r["name"]:
            r["sleep__interval__start_time"] = "2025-01-10T22:00:00+00:00"
            r["sleep__interval__end_time"] = "2025-01-11T06:00:00+00:00"
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1
    active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        f"where session_id like '%test-moved-{night_str}%'",
    )
    assert active == [(True,)], "moved source row must stay active, not be soft-deleted"


def test_incremental_run_on_empty_target_loads_all_rows(dbt_exe: str, dbt_project: Path) -> None:
    """An incremental run against existing-but-empty fact tables loads every row.

    The tables exist (so the build is incremental, not a full refresh) but
    hold no rows -- the truncated/reset case. An empty target must yield an
    unbounded window, so all history is reloaded, not just the last 7 days.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline = _active_snapshot(duckdb_path)

    for model in FACT_MODELS:
        _execute(duckdb_path, f"delete from reporting_dev.{model}")

    result = _run_dbt(dbt_exe, dbt_project, ["build"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    after = _active_snapshot(duckdb_path)
    assert after == baseline, "incremental run on empty target did not reload all rows"


def test_rollout_migrates_preexisting_rows_without_is_active(
    dbt_exe: str, dbt_project: Path
) -> None:
    """Rollout: fact rows predating is_active are migrated to active.

    Simulates the pre-rollout tables (plain tables with no is_active column)
    by dropping the column, then runs an incremental build. The migration
    branch must activate the pre-existing rows, leaving no NULL is_active
    and the same active snapshot as a full refresh.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline = _active_snapshot(duckdb_path)

    for model in FACT_MODELS:
        _execute(duckdb_path, f"alter table reporting_dev.{model} drop column is_active")

    result = _run_dbt(dbt_exe, dbt_project, ["build"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    for model in FACT_MODELS:
        nulls = _query(
            duckdb_path,
            f"select count(*) from reporting_dev.{model} where is_active is null",
        )
        assert nulls == [(0,)], f"{model} still has NULL is_active after rollout migration"
    after = _active_snapshot(duckdb_path)
    assert after == baseline, "rollout migration diverged from full refresh"
