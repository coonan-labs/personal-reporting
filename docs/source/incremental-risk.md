# Incremental models: accepted risk

The three event fact models (`fct_health_session_v1`, `fct_habit_occurrence_v1`,
`fct_engagement_v1`) are incremental. This note records the residual risk we
accept by going incremental, and the bound on how long it can last.

## How the incremental load works

Each incremental run reprocesses a trailing **7-day window**:

- A `pre_hook` deletes target rows in the window (event date within 7 days of
  the watermark), so rows that vanished or were reclassified in the source are
  removed.
- The model then recomputes the same window from its upstream models and
  `merge`s it back in (upsert on the surrogate key).

This handles the cases a plain merge-on-watermark cannot:

- **Health sessions**: a session superseded by a more robust recording (e.g.
  STAGES replacing CLASSIC for the same night) is deleted, not double-counted.
- **Engagement**: an engagement whose associations changed is fully
  recomputed, so all its association rows get the current `associate_count`
  and `engagement_kind`, not just the new row.
- **Habit occurrences**: a reclassification that changes `habit_key` (e.g.
  `met_1to1` to `met_group`) removes the orphaned old occurrence.

The watermark is clamped to the current time, so a corrupt future event date
cannot permanently advance it and silently stop ingestion. Rows with a null
event timestamp are reprocessed on every run (they fall back to the session
date, or to the `1900-01-01` sentinel for engagements and habits).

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
from scratch, healing any divergence. So the facts can diverge from their
inputs for **at most about a month**, and only for the cases above; everything
within the 7-day window is corrected on the next scheduled run.

If a threshold change or an old-record correction needs to be reflected
sooner, trigger a manual full refresh via the `manual-load-transform`
workflow (`force_full_refresh`) instead of waiting for the monthly run.
