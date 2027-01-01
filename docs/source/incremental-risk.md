# Incremental models: accepted risk

The three event fact models (`fct_health_session_v1`, `fct_habit_occurrence_v1`,
`fct_engagement_v1`) are incremental. This note records how the incremental
load works, the residual risk we accept by going incremental, and the bound on
how long it can last.

## How the incremental load works

Each model carries an `is_active` boolean (a soft-delete / deactivate flag).
Each incremental run reprocesses a trailing window in a single SQL
statement, with no hook and no physical delete. The window length differs
per model: `fct_engagement_v1` uses 7 days; `fct_health_session_v1` starts
8 days before the target's max date, covering 9 calendar dates inclusive
(a 7-day window plus a 1-day lookback, because the overlap dedup in
`core_sleep_sessions` is on `started_at` intervals, so a session pair
straddling midnight can fall in different `session_date` values);
`fct_habit_occurrence_v1` uses 14 days (a 7-day window plus up to a week of
week-bucket lag, because community habit dates are week starts -- an
engagement up to 6 days inside the window can bucket to a `habit_date`
outside a 7-day window):

- Rows currently in the source, in the window, are emitted with
  `is_active = true`. A source row not yet in the target is also emitted
  with `is_active = true` even if its event date is older than the window
  (a late-arriving backfill), so backfills are not silently absent until
  the monthly full refresh. A source row whose target row was soft-deleted
  (`is_active = false`) and later returns to the source is reactivated
  the same way, regardless of date.
- Target rows no longer in the source are emitted with `is_active = false`
  (soft-deleted). They are retained, not removed, until a full refresh
  rebuilds the table from the source. The deactivated branch compares
  target keys against the **unwindowed** source key set and has **no
  window filter**: a retroactive key change outside the window (a STAGES
  recording superseding a CLASSIC session for an old night, a contact
  swapped on an old engagement, a habit reclassified on an old engagement)
  deactivates the old row, so the new key loaded by the backfill branch
  replaces it instead of double-counting it. A source row whose event date
  moved out of the window is not falsely soft-deleted either, because it
  is still in the source key set (it stays active with its stale date
  until a full refresh).
- The model `merge`s the result back in (upsert on the surrogate key).

The window start is computed once from the target before any change, so the
cutoff cannot shift mid-run. The active branch filters on the effective
`date_key` (`coalesce(d.date_key, '1900-01-01')`); the deactivated branch
deliberately has no date predicate at all (it is unwindowed), so a
retroactive key change deactivates regardless of date -- do not "restore" a
window filter there. Out-of-spine source dates map to the `1900-01-01`
sentinel and are reprocessed every run, so the branches cannot diverge for
them. The watermark is clamped to the current date, so a corrupt future
event date cannot permanently advance it. Future-dated rows are excluded
from the active branch -- this is an intentional behaviour choice, not
just corruption defence: the facts count events that have happened, so a
HubSpot meeting scheduled for next week does not count in `met_1to1` /
`met_group` until it has happened. The exclusion applies on both the
`date_key` and the raw event date: a date beyond the spine (before 2016
or after 2030) maps to the `1900-01-01` sentinel, which would otherwise
pass the `date_key` filter and be counted while an in-spine future row
is not. A future-dated row already present in the target is migrated to
inactive on rollout (see below) and stays inactive until its date
arrives, when the active branch reactivates it. An empty target yields
an unbounded window (the coalesce default is `1900-01-01`), so a
truncated or reset table reloads all history.

## Rollout: migrating pre-existing tables

These marts were plain tables before going incremental, so the first
incremental run meets tables with no `is_active` column. Two things make
that safe:

- **Migration branch.** Each model also emits target rows predating the
  column (`is_active is null`) outside the window as active, so a rollout
  without a full refresh does not silently drop history from metrics.
  Future-dated rows (`date_key > current_date`) are the exception: they
  are migrated to inactive, not active, because the active branch excludes
  future rows -- activating them would count an event dated before this PR
  ships but not one dated after it. The active branch excludes them and
  the deactivated branch only touches keys absent from the source, so
  without the future arm a pre-existing future row would be selected by no
  branch and keep `is_active` NULL, failing the `not_null` data test. After the first incremental run there are no NULLs left and
  the branch is a no-op. Only rows still in the source are migrated: a
  pre-existing row whose key is absent from the source is handled by the
  (unwindowed) deactivated branch instead, so no key is emitted twice. One
  subtlety: `on_schema_change` adds the column *after* the model SQL runs,
  so the branch cannot reference `t.is_active` when the column does not
  exist yet (DuckDB raises a binder error). Which `WHERE` clause to use is
  therefore decided at compile time from the target's actual columns
  (`adapter.get_columns_in_relation`): when the column is missing, all
  pre-existing rows outside the window are migrated; when it exists, only
  the NULL rows are. The same compile-time list guards the active branch's
  reactivation predicate (`t.is_active = false`), which is only referenced
  once the column exists.
- **No `not_null` constraint on `is_active`.** DuckDB cannot `ADD` a `NOT
  NULL` column to a non-empty table (verified: `ConstraintException`), so a
  `not_null` constraint would make the rollout `ALTER` fail before the
  migration branch could run. The column is therefore nullable in the
  contract, and a `not_null` **data test** on `is_active` is the enforcement
  instead -- it fails the build loudly if any NULLs remain after a run.

A one-time full refresh on rollout is still the cleanest path (it rebuilds
the tables with `is_active` populated for every row), via the
`manual-load-transform` workflow (`force_full_refresh`). The migration branch
exists so that if a scheduled incremental run lands first, history is
preserved rather than silently dropped.

Note: the migration behaviour is validated on the mock target (DuckDB) only.
The "added column is NULL, not defaulted false" assumption is adapter-specific,
so the first production run on MotherDuck deserves a glance (check that no
`is_active` is NULL and that the active counts match the pre-rollout totals)
-- the PR body already notes this for prod-md.

## Why `append_new_columns`

`on_schema_change = 'append_new_columns'` is set because dbt 2.x rejects
incremental models with enforced contracts when `on_schema_change` is the
default `ignore` (error dbt1005). `append_new_columns` is the conservative
choice: it only adds new columns. `sync_all_columns` would also be correct --
it aligns the target to the contract (adds new columns, drops columns no
longer modelled, fixes types) and would not drop a column the contract still
defines -- but no renames or removals are expected here, so the least
destructive option is used. The trade-off is that if a column is renamed or
removed from the model in future, `append_new_columns` will leave the stale
column in the target (harmless, but the table drifts from the contract until
a full refresh).

Downstream queries must filter `is_active = true`. The semantic-layer metrics
on `fct_habit_occurrence_v1` and `fct_engagement_v1` do so in their
expressions; `fct_health_session_v1` has no semantic model, so its consumers
filter it directly.

This handles the cases a plain merge-on-watermark cannot:

- **Health sessions**: a session superseded by a more robust recording (e.g.
  STAGES replacing CLASSIC for the same night) is deactivated, not
  double-counted.
- **Engagement**: an engagement in the window whose associations changed is
  fully recomputed, so all its association rows get the current
  `associate_count` and `engagement_kind`, not just the new row. For an
  engagement **outside** the window, only the new association key is loaded
  (backfill); the sibling rows keep their old `associate_count` /
  `engagement_kind`, so the same engagement can briefly carry inconsistent
  degenerate fields (one row says `1to1`, another `group`) until the
  monthly full refresh. `count(distinct engagement_id)` metrics are
  unaffected; grouping by `engagement_kind` can double-count such an
  engagement in the meantime.
- **Habit occurrences**: a reclassification that changes `habit_key` (e.g.
  `met_1to1` to `met_group`) deactivates the orphaned old occurrence.

## Accepted residual risk

The window bounds what an incremental run can correct. The following
are **not** picked up by an incremental run and can leave the facts diverging
from their upstream inputs until a full refresh:

- A **change** to an existing session, engagement, or habit occurrence older
  than the window (e.g. a late correction to an old sleep session). Note
  this is about changes to rows already in the target that keep the same
  key: a **brand-new** backfilled row is loaded regardless of its date, and
  a **key change** (supersede, contact swap, reclassification) deactivates
  the old row regardless of its date (see "How the incremental load
  works"), so only same-key edits to existing old rows wait for the full
  refresh. One partial case: a contact added to an engagement from a month
  ago **does** load the new association (backfill), but the engagement's
  sibling rows keep their old `associate_count` / `engagement_kind` (see
  above), so the degenerate fields are inconsistent until the full
  refresh. For habits the window is 14 days on the week-start `habit_date`,
  which covers engagements up to ~20 days old; for health it is 9 calendar
  dates on `session_date`; for engagement 7 days on `occurred_at`.
- A **`dim_habit`** reference row added or changed after occurrences in its
  effective period were loaded. Yearly reference rows resolve per occurrence
  date, so a new year's row added before its `start_date` is not retroactive;
  but the fact only reprocesses the trailing window, so a late-added or
  edited row is not reflected in older occurrences in its period until a
  full refresh.

## The bound: monthly full refresh

The divergence above is bounded by the **monthly reconciliation workflow**
(first Sunday of the month), which reloads Notion and Google Health with
`--full` and runs dbt with `--full-refresh`. That rebuilds these three marts
from scratch, healing any divergence (and dropping soft-deleted rows). So the
facts can diverge from their inputs for **at most about a month**, and only
for the cases above; everything within each model's window is corrected on
the next scheduled run.

If a threshold change or an old-record correction needs to be reflected
sooner, trigger a manual full refresh via the `manual-load-transform`
workflow (`force_full_refresh`) instead of waiting for the monthly run.

## Regression coverage

`tests/unit/dbt/test_incremental_parity.py` covers this behaviour on the mock
target: full-refresh vs incremental parity (active counts and row hashes), a
superseded session being soft-deleted (in-window and for an old night), an
incremental run on existing-but-empty fact tables loading every row, a
rollout migration (pre-existing tables without `is_active`) leaving no NULLs
and matching a full refresh, a rollout migration of a pre-existing
future-dated row (migrated to inactive, not left NULL, and reactivated on
the next build once its date arrives), a brand-new future event not being
loaded (both in-spine and out-of-spine, closing the sentinel loophole), an
in-window value change on an existing key updating the measure without
duplicating the row, a backfilled old session being loaded by an
incremental run, a source row whose event date moves out of the window
staying active (not falsely soft-deleted), a soft-deleted session that
returns to the source being reactivated, a contact swapped on an old
engagement deactivating the old association, and a habit reclassified
(met_group to met_1to1) on an old engagement deactivating the old
occurrence.

The tests are marked `dbt` and excluded from the default `mise run test`
task, because they run dbt builds and are slow. They run explicitly in
`test-transforms.yml`. Each test runs in an isolated copy of the dbt project
(a tmp dir), so it never touches the shared `dbt/dbt.duckdb` or the
checked-in fixtures.
