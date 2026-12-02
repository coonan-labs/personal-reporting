-- ============================================================================
-- MART LAYER: Habit Occurrence Fact
-- ============================================================================
-- Purpose: One row per habit occurrence per tracking period, with completion
--          resolved against dim_habit.
--
-- Sources: int_habits (occurrences), dim_habit (goal rules), dim_date (keys)
-- Output: One row per habit occurrence
-- Incremental: soft-delete on habit_occurrence_key. Each incremental run
--          reprocesses a trailing 7-day window (by habit_date). Rows
--          currently in the source are emitted with is_active = true; target
--          rows in the window that are no longer in the source are emitted
--          with is_active = false (a soft delete -- no rows are physically
--          removed, and no hook runs). A reclassification that changes
--          habit_key (e.g. met_1to1 to met_group) therefore removes the
--          orphaned old occurrence by deactivating it. A source row not yet
--          in the target is loaded even if its habit_date is older than the
--          window (a late-arriving backfill), so backfills are not silently
--          absent until the monthly full refresh. The deactivated branch
--          compares target keys against the unwindowed source key set, so a
--          source row whose habit_date moved out of the window is not
--          falsely soft-deleted (it stays active with its stale date until
--          the monthly full refresh). The window start is
--          computed once from the target before any change, so the cutoff
--          cannot shift mid-run. Both the active and deactivated branches
--          filter on the same effective date_key
--          (coalesce(d.date_key, '1900-01-01')), so they cannot diverge for
--          dates outside the dim_date spine. An empty target yields an
--          unbounded window (the coalesce default is '1900-01-01'), so a
--          truncated or reset table reloads all history. Rows predating the
--          is_active column (is_active is null) outside the window are
--          migrated to active, so a rollout without a full refresh does not
--          silently drop history from metrics; a not_null data test on
--          is_active fails loudly if any NULLs remain. The watermark is
--          max(date_key), which is the habit_date (the '1900-01-01'
--          sentinel is a minimum, so it cannot skew max()), clamped to the
--          current date so a corrupt future habit_date cannot permanently
--          advance it, and future-dated rows within the dim_date spine are
--          excluded from the active branch (dates beyond the spine map to
--          the '1900-01-01' sentinel and are reprocessed). Rows with a null
--          habit_date (date_key '1900-01-01') are
--          reprocessed every run. Downstream queries must filter
--          is_active = true; the semantic model does so.
--          Accepted risk: a change to dim_habit (e.g. a threshold change)
--          retroactively changes is_complete for all historical occurrences
--          and is not reprocessed until the monthly full refresh (see
--          docs/source/incremental-risk.md).
-- ============================================================================

{{ config(
    materialized = 'incremental',
    unique_key = 'habit_occurrence_key',
    incremental_strategy = 'merge',
    on_schema_change = 'append_new_columns',
) }}

with
-- Import CTEs: one per upstream model, selected as-is
int_habits as (

    select
        habit_key,
        source_id,
        habit_date,
        habit_period,
        habit,
        habit_value
    from {{ ref('int_habits') }}

),

dim_habit as (

    select
        habit_key,
        habit_type,
        threshold,
        is_below_threshold
    from {{ ref('dim_habit', v=1) }}

),

dim_date as (

    select
        date_key,
        date_day
    from {{ ref('dim_date', v=1) }}

),

-- Window start: the trailing 7-day window, computed once from the target
-- before any change. On a full refresh the window is unbounded. An empty
-- target yields an unbounded window too: the coalesce default is
-- '1900-01-01', so max() being null (no rows) does not shrink the window
-- to the last 7 days.
window_start as (

    {% if is_incremental() %}
    select
        least(
            coalesce(max(cast(date_key as date)), cast('1900-01-01' as date)),
            current_date
        ) - interval 7 day as window_start
    from {{ this }}
    {% else %}
    select cast('1900-01-01' as date) as window_start
    {% endif %}

),

-- Current occurrences: source rows in the window, active. A source row not
-- yet in the target is also loaded even if its habit_date is older than
-- the window (a late-arriving backfill), so it is not silently absent
-- until the monthly full refresh.
current_occurrences as (

    select
        h.habit_key as habit_occurrence_key,
        coalesce(d.date_key, '1900-01-01') as date_key,
        coalesce(g.habit_key, 'UNKNOWN_HABIT') as habit_key,
        h.habit_period,
        h.source_id,
        cast(h.habit_value as numeric(38, 9)) as habit_value,
        case
            when g.habit_type = 'tickbox'
                then h.habit_value = 1.0
            when g.habit_type = 'number' and not coalesce(g.is_below_threshold, false)
                then h.habit_value >= g.threshold
            when g.habit_type = 'number' and coalesce(g.is_below_threshold, false)
                then h.habit_value <= g.threshold
        end as is_complete,
        true as is_active
    from int_habits as h
    left join dim_habit as g on h.habit = g.habit_key
    left join dim_date as d on h.habit_date = d.date_day
    cross join window_start as w
    {% if is_incremental() %}
    left join {{ this }} as t on t.habit_occurrence_key = h.habit_key
    {% endif %}
    -- One effective-date predicate on date_key, shared with the deactivated
    -- branch below: a source date outside the dim_date spine maps to the
    -- '1900-01-01' sentinel and is reprocessed every run, never
    -- soft-deleted by a predicate mismatch. Future-dated rows are excluded
    -- (the watermark clamp alone would leave them active); the future-date
    -- exclusion applies to backfills too.
    where cast(coalesce(d.date_key, '1900-01-01') as date) <= current_date
        and (
            cast(coalesce(d.date_key, '1900-01-01') as date) >= w.window_start
            or coalesce(d.date_key, '1900-01-01') = '1900-01-01'
            {% if is_incremental() %}
            or t.habit_occurrence_key is null
            {% endif %}
        )

),

-- Unwindowed source keys: every habit occurrence key present in the
-- source, regardless of date. The deactivated branch compares against
-- this (not the windowed current_occurrences), so a source row whose
-- habit_date moved out of the window is not falsely soft-deleted.
source_keys as (

    select distinct habit_key as habit_occurrence_key
    from int_habits

),

final as (

    select * from current_occurrences

    {% if is_incremental() %}
    -- Deactivated occurrences: target rows in the window that are no longer
    -- in the source (e.g. a reclassified habit whose habit_key changed).
    -- Compared against the unwindowed source_keys, not the windowed
    -- current_occurrences, so a source row whose habit_date moved out of
    -- the window does not falsely soft-delete its target row (it stays
    -- active with its stale date until the monthly full refresh).
    -- Soft-deleted by setting is_active = false; no rows are physically
    -- removed.
    union all
    select
        t.habit_occurrence_key,
        t.date_key,
        t.habit_key,
        t.habit_period,
        t.source_id,
        t.habit_value,
        t.is_complete,
        false as is_active
    from {{ this }} as t
    cross join window_start as w
    left join source_keys as sk on t.habit_occurrence_key = sk.habit_occurrence_key
    where sk.habit_occurrence_key is null
        and (
            cast(t.date_key as date) >= w.window_start
            or t.date_key = '1900-01-01'
        )
    -- Migration: rows predating the is_active column outside the window are
    -- activated, so a rollout without a full refresh does not silently drop
    -- history from metrics. Disjoint from the deactivated branch above
    -- (inside the window) and from the active branch (in the source), so no
    -- key is emitted twice. After the first incremental run there are no
    -- NULLs left and this branch is a no-op. A not_null data test on
    -- is_active fails loudly if any NULLs remain.
    -- The column is added by on_schema_change AFTER this SQL runs, so the
    -- branch cannot reference t.is_active when the column does not exist
    -- yet: which WHERE clause to use is decided at compile time from the
    -- target's actual columns.
    union all
    select
        t.habit_occurrence_key,
        t.date_key,
        t.habit_key,
        t.habit_period,
        t.source_id,
        t.habit_value,
        t.is_complete,
        true as is_active
    from {{ this }} as t
    cross join window_start as w
    {% set target_cols = adapter.get_columns_in_relation(this) | map(attribute='name') | list %}
    {% if 'is_active' not in target_cols %}
    where cast(t.date_key as date) < w.window_start
        and t.date_key <> '1900-01-01'
    {% else %}
    where t.is_active is null
        and cast(t.date_key as date) < w.window_start
        and t.date_key <> '1900-01-01'
    {% endif %}
    {% endif %}

)

select * from final
