# Incremental models: accepted risk

The three event fact models (`fct_health_session_v1`, `fct_habit_occurrence_v1`,
`fct_engagement_v1`) are incremental. This note records how the incremental
load works, the residual risk we accept by going incremental, and the bound on
how long it can last.

## How the incremental load works

Each model carries an `is_active` boolean (a soft-delete / deactivate flag).
Each incremental run reprocesses a trailing **7-day window** in a single SQL
statement, with no hook and no physical delete:

- Rows currently in the source, in the window, are emitted with
  `is_active = true`.
- Target rows in the window that are no longer in the source are emitted with
  `is_active = false` (soft-deleted). They are retained, not removed, until a
  full refresh rebuilds the table from the source.
- The model `merge`s the result back in (upsert on the surrogate key).

The window start is computed once from the target before any change, so the
cutoff cannot shift mid-run. The active and deactivated branches use the same
window and the same null/sentinel handling, so they cannot diverge. The
watermark is clamped to the current date, so a corrupt future event date
cannot permanently advance it and silently stop ingestion. Rows with a null
event timestamp (date_key `1900-01-01`) are reprocessed on every run.

Downstream queries must filter `is_active = true`. The semantic-layer metrics
on `fct_habit_occurrence_v1` and `fct_engagement_v1` do so in their
expressions; `fct_health_session_v1` has no semantic model, so its consumers
filter it directly.

This handles the cases a plain merge-on-watermark cannot:

- **Health sessions**: a session superseded by a more robust recording (e.g.
  STAGES replacing CLASSIC for the same night) is deactivated, not
  double-counted.
- **Engagement**: an engagement whose associations changed is fully
  recomputed, so all its association rows get the current `associate_count`
  and `engagement_kind`, not just the new row.
- **Habit occurrences**: a reclassification that changes `habit_key` (e.g.
  `met_1to1` to `met_group`) deactivates the orphaned old occurrence.

## Accepted residual risk

The 7-day window bounds what an incremental run can correct. The following
are **not** picked up by an incremental run and can leave the facts diverging
from their upstream inputs until a full refresh:

- A change to a session, engagement, or habit occurrence **older than 7 days**
  (e.g. a contact added to an engagement from a month ago, or a late
  correction to an old sleep session).
- A change to **`dim_habit`** (e.g. a threshold change), which retroactively
  changes `is_complete` for **all** historical habit occurrences. `dim_habit`
  is a full-refresh SCD1 dimension rebuilt every run, but the fact only
  reprocesses the trailing window, so a threshold change is not reflected in
  older occurrences until a full refresh.

## The bound: monthly full refresh

The divergence above is bounded by the **monthly reconciliation workflow**
(first Sunday of the month), which reloads Notion and Google Health with
`--full` and runs dbt with `--full-refresh`. That rebuilds these three marts
from scratch, healing any divergence (and dropping soft-deleted rows). So the
facts can diverge from their inputs for **at most about a month**, and only
for the cases above; everything within the 7-day window is corrected on the
next scheduled run.

If a threshold change or an old-record correction needs to be reflected
sooner, trigger a manual full refresh via the `manual-load-transform`
workflow (`force_full_refresh`) instead of waiting for the monthly run.

## Regression coverage

`tests/unit/dbt/test_incremental_parity.py` covers this behaviour on the mock
target: full-refresh vs incremental parity (active counts and row hashes), a
superseded session being soft-deleted, and an incremental run on an empty
target loading every row.
