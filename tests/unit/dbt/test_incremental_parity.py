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
- A retroactive key change outside the window does not double-count: a
  STAGES session superseding a CLASSIC session for an old night, a contact
  swapped on an old engagement, and a habit reclassified (met_group to
  met_1to1) on an old engagement all deactivate the old key.
- A soft-deleted row that returns to the source is reactivated.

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
from datetime import UTC, date, datetime, timedelta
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


def _today_utc() -> date:
    """Today in UTC, matching the model's current_date.

    The dbt subprocess runs with TZ=UTC, so the model's current_date is the
    UTC date. date.today() would use the local timezone instead and could
    disagree by a day near midnight.
    """
    return datetime.now(UTC).date()


def _surrogate_key(*parts: str) -> str:
    """dbt_utils.generate_surrogate_key: md5 of the '-' joined fields."""
    return hashlib.md5("-".join(parts).encode()).hexdigest()


def _sleep_fixture(project_dir: Path) -> Path:
    return project_dir / "test_fixtures" / "google_health" / "google_health__sleep.csv"


def _meetings_to_contacts_fixture(project_dir: Path) -> Path:
    return project_dir / "test_fixtures" / "hubspot" / "hubspot__meetings_to_contacts.csv"


def _set_meeting_contact(project_dir: Path, engagement_id: str, contact_id: str | None) -> None:
    """Set the (single) contact association for a meeting in the fixture.

    The checked-in fixture's associations reference engagement ids that do
    not exist, so stg_hubspot__engagement_contacts is empty; this helper
    adds a real association for a real engagement. Any earlier test row for
    the engagement is removed first, so calling it twice models a swap.
    Passing contact_id=None removes the association entirely.
    """
    fixture = _meetings_to_contacts_fixture(project_dir)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    rows = [r for r in rows if not r["_dlt_id"].startswith("test-contact-")]
    if contact_id is not None:
        tmpl = rows[0]
        row = dict(tmpl)
        row["association_types"] = tmpl["association_types"]
        row["to_object_id"] = contact_id
        row["_hubspot__meetings_id"] = engagement_id
        row["_hubspot__meetings_updated_at"] = "2025-03-19 12:45:00+00:00"
        row["_dlt_load_id"] = "1775929431.6166284"
        row["_dlt_id"] = f"test-contact-{engagement_id}-{contact_id}"
        rows.append(row)
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _append_sleep_rows(fixture: Path, new_rows: list[dict]) -> None:
    """Append rows to the (temp) sleep fixture, preserving its columns."""
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    rows.extend(new_rows)
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _remove_sleep_rows(fixture: Path, name_substr: str) -> None:
    """Remove fixture rows whose name contains the given substring."""
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    rows = [r for r in rows if name_substr not in r["name"]]
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _sleep_row(
    tmpl: dict, suffix: str, sleep_type: str, start: str, end: str, minutes: str
) -> dict:
    """A sleep fixture row copied from the template with a new identity."""
    row = dict(tmpl)
    row["name"] = f"users/1572136180662765935/dataTypes/sleep/dataPoints/{suffix}"
    row["sleep__type"] = sleep_type
    row["sleep__interval__start_time"] = start
    row["sleep__interval__end_time"] = end
    row["sleep__summary__minutes_asleep"] = minutes
    row["_dlt_id"] = suffix
    return row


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
    night = _today_utc() - timedelta(days=1)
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
    night = _today_utc() - timedelta(days=1)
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


def test_superseded_old_session_is_soft_deleted(dbt_exe: str, dbt_project: Path) -> None:
    """A STAGES session superseding a CLASSIC one for an OLD night deactivates it.

    Regression for rev-5 blocking: the rev-4 backfill fix loaded the new
    STAGES key regardless of date, but the windowed deactivated branch left
    the old CLASSIC row active, double-counting the night. The deactivated
    branch is now unwindowed, so the old row is deactivated and the active
    count rises by one (the replacement), not two.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_health_session_v1")

    fixture = _sleep_fixture(dbt_project)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
    classic = _sleep_row(
        tmpl,
        "test-old-classic-20250201",
        "CLASSIC",
        "2025-02-01T22:00:00+00:00",
        "2025-02-02T06:00:00+00:00",
        "450",
    )
    _append_sleep_rows(fixture, [classic])

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1

    stages = _sleep_row(
        tmpl,
        "test-old-stages-20250201",
        "STAGES",
        "2025-02-01T22:00:00+00:00",
        "2025-02-02T06:30:00+00:00",
        "470",
    )
    _append_sleep_rows(fixture, [stages])

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    # The replacement is active; the superseded CLASSIC is not -- the night
    # is counted once, not twice.
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1
    classic_active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        "where session_id like '%test-old-classic-20250201%'",
    )
    stages_active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        "where session_id like '%test-old-stages-20250201%'",
    )
    assert classic_active == [(False,)], "superseded old CLASSIC must be inactive"
    assert stages_active == [(True,)], "STAGES replacement must be active"


def test_soft_deleted_session_that_reappears_is_reactivated(
    dbt_exe: str, dbt_project: Path
) -> None:
    """A soft-deleted row whose source row returns is reactivated.

    Regression for rev-5 medium: branch 1 only re-emitted a key when it was
    in-window or absent from the target, so a target row with is_active =
    false and an old event date that later returned to the source stayed
    inactive forever. The active branch now also re-emits inactive target
    rows that are back in the source.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_health_session_v1")

    fixture = _sleep_fixture(dbt_project)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
    session = _sleep_row(
        tmpl,
        "test-reappear-20250205",
        "STAGES",
        "2025-02-05T22:00:00+00:00",
        "2025-02-06T06:00:00+00:00",
        "440",
    )
    _append_sleep_rows(fixture, [session])

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1

    # Remove the source row: the target row is soft-deleted.
    _remove_sleep_rows(fixture, "test-reappear-20250205")
    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count
    inactive = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        "where session_id like '%test-reappear-20250205%'",
    )
    assert inactive == [(False,)], "removed session must be soft-deleted"

    # The source row returns: the target row must reactivate.
    _append_sleep_rows(fixture, [session])
    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1
    active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_health_session_v1 "
        "where session_id like '%test-reappear-20250205%'",
    )
    assert active == [(True,)], "reappearing session must be reactivated"


def test_contact_swap_on_old_engagement_deactivates_old_key(
    dbt_exe: str, dbt_project: Path
) -> None:
    """Swapping a contact on an old engagement deactivates the old association.

    Regression for rev-5 blocking (engagement): the fixture's associations
    reference engagement ids that do not exist, so the test adds a real one.
    Meeting 75353410387 (2025-03-19) starts with no contacts. Adding contact
    A creates a new key via backfill; swapping A for B must deactivate A's
    row, so the engagement keeps exactly one active association at each
    step -- no double-count.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_engagement_v1")

    engagement_id = "75353410387"
    contact_a = "131430860823"
    contact_b = "82785701730"

    # Step 1: add contact A (0 -> 1 contact).
    _set_meeting_contact(dbt_project, engagement_id, contact_a)
    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_engagement_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_engagement_v1") == baseline_count
    rows_a = _query(
        duckdb_path,
        "select person_key, associate_count, engagement_kind, is_active "
        "from reporting_dev.fct_engagement_v1 "
        f"where engagement_id = '{engagement_id}' order by person_key",
    )
    assert len(rows_a) == 2, "old no-contact row + new contact-A row"
    active_a = [r for r in rows_a if r[3]]
    assert len(active_a) == 1, "exactly one active association after adding A"
    assert active_a[0][0] == _surrogate_key(contact_a), "active row must be contact A"
    assert active_a[0][1] == 1 and active_a[0][2] == "1to1"
    inactive_a = [r for r in rows_a if not r[3]]
    assert inactive_a[0][0] == "UNKNOWN_PERSON", "old no-contact row must be inactive"

    # Step 2: swap A for B.
    _set_meeting_contact(dbt_project, engagement_id, contact_b)
    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_engagement_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_engagement_v1") == baseline_count
    rows_b = _query(
        duckdb_path,
        "select person_key, is_active from reporting_dev.fct_engagement_v1 "
        f"where engagement_id = '{engagement_id}' order by person_key",
    )
    assert len(rows_b) == 3, "no-contact + A + B rows"
    active_b = [r for r in rows_b if r[1]]
    assert len(active_b) == 1, "exactly one active association after the swap"
    assert active_b[0][0] == _surrogate_key(contact_b), "active row must be contact B"
    assert dict(rows_b)[_surrogate_key(contact_a)] is False, "contact A must be inactive"


def test_habit_reclassification_on_old_engagement_deactivates_old_key(
    dbt_exe: str, dbt_project: Path
) -> None:
    """Reclassifying an old engagement (met_group -> met_1to1) deactivates the old key.

    Regression for rev-5 blocking (habit): meeting 75353410387 (2025-03-19)
    starts with no contacts, so its community habit is met_group (week of
    2025-03-17). Adding one contact reclassifies it to met_1to1, a new
    habit_occurrence_key loaded via backfill. The old met_group key must be
    deactivated, so the habit is counted once, not twice.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_habit_occurrence_v1")

    engagement_id = "75353410387"
    old_key = _surrogate_key(engagement_id, "met_group")
    new_key = _surrogate_key(engagement_id, "met_1to1")

    _set_meeting_contact(dbt_project, engagement_id, "131430860823")
    # +fct_habit_occurrence_v1: int_habits is a materialized table (not a
    # view), so it must be rebuilt too, or the fact reads the stale table
    # from the full refresh and never sees the reclassification.
    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "+fct_habit_occurrence_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_habit_occurrence_v1") == baseline_count
    rows = _query(
        duckdb_path,
        "select habit_occurrence_key, is_active from reporting_dev.fct_habit_occurrence_v1 "
        f"where source_id = '{engagement_id}' and habit_period = 'week'",
    )
    assert len(rows) == 2, "old met_group + new met_1to1 occurrence"
    assert dict(rows)[old_key] is False, "old met_group occurrence must be inactive"
    assert dict(rows)[new_key] is True, "new met_1to1 occurrence must be active"


def test_rollout_migrates_future_dated_row(dbt_exe: str, dbt_project: Path) -> None:
    """Rollout: a pre-existing future-dated row is migrated, not left NULL.

    Regression for rev-6: the migration branch only covered date_key <
    window_start, so a pre-existing row with a future date_key (still in
    the source, e.g. a scheduled HubSpot meeting the old model did not
    filter) was selected by no branch -- the active branch excludes future
    rows, the deactivated branch only touches keys absent from the source
    -- and kept is_active NULL, failing the not_null data test. The
    migration predicate now also covers date_key > current_date.

    Regression for rev-7: the migration must deactivate the future row,
    not activate it. Activating it would count a meeting scheduled before
    this PR ships but not one scheduled after it (new future rows are
    excluded by the active branch). The row reactivates on the next build
    once its date arrives -- here the source date is in the past (the
    future date_key was seeded on the target only), so a second build
    reactivates it.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_engagement_v1")

    # Seed a future-dated row: move one engagement's target date_key into
    # the future. Its key stays in the source (the engagement exists), so
    # the deactivated branch must not touch it and the active branch
    # excludes it -- only the migration branch can give it an is_active
    # value. The same predicate is in all three models; engagement is the
    # realistic case (a scheduled meeting).
    engagement_id = "111174184483"
    future = (_today_utc() + timedelta(days=30)).isoformat()
    _execute(
        duckdb_path,
        f"update reporting_dev.fct_engagement_v1 set date_key = '{future}' "
        f"where engagement_id = '{engagement_id}'",
    )
    _execute(duckdb_path, "alter table reporting_dev.fct_engagement_v1 drop column is_active")

    result = _run_dbt(dbt_exe, dbt_project, ["build"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    nulls = _query(
        duckdb_path,
        "select count(*) from reporting_dev.fct_engagement_v1 where is_active is null",
    )
    assert nulls == [(0,)], "future-dated row must be migrated, not left NULL"
    assert _active_count(duckdb_path, "fct_engagement_v1") == baseline_count - 1
    future_active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_engagement_v1 "
        f"where engagement_id = '{engagement_id}'",
    )
    assert future_active == [(False,)], "future-dated row must be inactive, not counted"

    # The source date for this engagement is in the past, so the next
    # incremental build reactivates it (the active branch's is_active =
    # false predicate) and restores the baseline count.
    result = _run_dbt(dbt_exe, dbt_project, ["build"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_engagement_v1") == baseline_count
    future_active = _query(
        duckdb_path,
        "select is_active from reporting_dev.fct_engagement_v1 "
        f"where engagement_id = '{engagement_id}'",
    )
    assert future_active == [(True,)], "future-dated row must reactivate once its date arrives"


def test_new_future_events_are_not_loaded(dbt_exe: str, dbt_project: Path) -> None:
    """A brand-new future event is not loaded, in-spine or out-of-spine.

    Regression for rev-7 #1: the active branch excludes future rows, so a
    source row dated after today must not be counted. The out-of-spine
    case (2031, beyond the dim_date spine) used to slip through: its
    date_key maps to the '1900-01-01' sentinel, which passes the date_key
    future filter and the sentinel clause, so it was counted while an
    in-spine future row (2029) was not. The raw event-date filter closes
    that loophole.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_health_session_v1")

    # A session dated tomorrow (in-spine future) and one dated 2031-06-15
    # (out-of-spine future, maps to the sentinel).
    fixture = _sleep_fixture(dbt_project)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
    tomorrow = _today_utc() + timedelta(days=1)
    tomorrow_str = tomorrow.strftime("%Y%m%d")
    future = _sleep_row(
        tmpl,
        f"test-future-{tomorrow_str}",
        "STAGES",
        f"{tomorrow.isoformat()}T22:00:00+00:00",
        f"{(tomorrow + timedelta(days=1)).isoformat()}T06:00:00+00:00",
        "450",
    )
    far_future = _sleep_row(
        tmpl,
        "test-future-20310615",
        "STAGES",
        "2031-06-15T22:00:00+00:00",
        "2031-06-16T06:00:00+00:00",
        "450",
    )
    rows.extend([future, far_future])
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count
    for suffix in (f"test-future-{tomorrow_str}", "test-future-20310615"):
        present = _query(
            duckdb_path,
            "select count(*) from reporting_dev.fct_health_session_v1 "
            f"where session_id like '%{suffix}%'",
        )
        assert present == [(0,)], f"future session {suffix} must not be loaded"


def test_in_window_same_key_update(dbt_exe: str, dbt_project: Path) -> None:
    """An in-window value change on an existing key updates the measure.

    Regression for rev-7 #4: the core incremental-update path -- a source
    row already in the target, still in the window, whose measure changes
    -- must update the target value without duplicating the row.
    """
    duckdb_path = _duckdb_path(dbt_project)
    _full_refresh_build(dbt_exe, dbt_project)
    baseline_count = _active_count(duckdb_path, "fct_health_session_v1")

    # Add a session dated yesterday (in-window) with 450 minutes asleep.
    fixture = _sleep_fixture(dbt_project)
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    tmpl = next(r for r in rows if "gap-fixture-20250218" in r["name"])
    night = _today_utc() - timedelta(days=1)
    night_str = night.strftime("%Y%m%d")
    session = _sleep_row(
        tmpl,
        f"test-update-{night_str}",
        "STAGES",
        f"{night.isoformat()}T22:00:00+00:00",
        f"{(night + timedelta(days=1)).isoformat()}T06:00:00+00:00",
        "450",
    )
    rows.append(session)
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1
    before = _query(
        duckdb_path,
        "select asleep_minutes from reporting_dev.fct_health_session_v1 "
        f"where session_id like '%test-update-{night_str}%'",
    )
    assert before == [(450,)], "new session must load with 450 minutes asleep"

    # The same session, re-recorded with 480 minutes asleep.
    rows = list(csv.DictReader(fixture.read_text().splitlines()))
    for r in rows:
        if f"test-update-{night_str}" in r["name"]:
            r["sleep__summary__minutes_asleep"] = "480"
    with fixture.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = _run_dbt(dbt_exe, dbt_project, ["build", "--select", "fct_health_session_v1"])
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert _active_count(duckdb_path, "fct_health_session_v1") == baseline_count + 1
    after = _query(
        duckdb_path,
        "select asleep_minutes from reporting_dev.fct_health_session_v1 "
        f"where session_id like '%test-update-{night_str}%'",
    )
    assert after == [(480,)], "in-window update must change the measure, not duplicate the row"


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
