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
--          orphaned old occurrence by deactivating it. The window start is
--          computed once from the target before any change, so the cutoff
--          cannot shift mid-run, and the active and deactivated branches use
--          the same window and the same null/sentinel handling, so they
--          cannot diverge. The watermark is max(date_key), which is the
--          habit_date (the '1900-01-01' sentinel is a minimum, so it cannot
--          skew max()), clamped to the current date so a corrupt future
--          habit_date cannot permanently advance it. Rows with a null
--          habit_date (date_key '1900-01-01') are reprocessed every run.
--          Downstream queries must filter is_active = true; the semantic
--          model does so.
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
-- before any change. On a full refresh the window is unbounded.
window_start as (

    {% if is_incremental() %}
    select
        least(
            coalesce(max(cast(date_key as date)), current_date),
            current_date
        ) - interval 7 day as window_start
    from {{ this }}
    {% else %}
    select cast('1900-01-01' as date) as window_start
    {% endif %}

),

-- Current occurrences: source rows in the window, active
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
    where h.habit_date >= w.window_start
        or h.habit_date is null

),

final as (

    select * from current_occurrences

    {% if is_incremental() %}
    -- Deactivated occurrences: target rows in the window that are no longer
    -- in the source (e.g. a reclassified habit whose habit_key changed).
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
    left join current_occurrences as c on t.habit_occurrence_key = c.habit_occurrence_key
    where c.habit_occurrence_key is null
        and (
            cast(t.date_key as date) >= w.window_start
            or t.date_key = '1900-01-01'
        )
    {% endif %}

)

select * from final
