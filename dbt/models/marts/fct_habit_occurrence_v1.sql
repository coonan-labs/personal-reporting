-- ============================================================================
-- MART LAYER: Habit Occurrence Fact
-- ============================================================================
-- Purpose: One row per habit occurrence per tracking period, with completion
--          resolved against dim_habit.
--
-- Sources: int_habits (occurrences), dim_habit (goal rules), dim_date (keys)
-- Output: One row per habit occurrence
-- Incremental: windowed recompute on habit_date. Each incremental run
--          reprocesses a trailing 7-day window: a pre-hook deletes target
--          rows in the window (so a reclassification that changes
--          habit_key, e.g. met_1to1 to met_group, removes the orphaned old
--          occurrence), then merge re-inserts the recomputed window. The
--          watermark is max(date_key), which is the habit_date (the
--          '1900-01-01' sentinel is a minimum, so it cannot skew max()),
--          clamped to the current date so a corrupt future habit_date
--          cannot permanently advance it. Rows with a null habit_date
--          (date_key '1900-01-01') are reprocessed every run.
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
    pre_hook = "{% if is_incremental() %}delete from {{ this }} where cast(date_key as date) >= (select least(max(cast(date_key as date)), current_date) - interval 7 day from {{ this }}) or date_key = '1900-01-01'{% endif %}",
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

-- Transform CTE: resolve foreign keys and completion against the goal rules
final as (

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
        end as is_complete
    from int_habits as h
    left join dim_habit as g on h.habit = g.habit_key
    left join dim_date as d on h.habit_date = d.date_day
    {% if is_incremental() %}
    -- Reprocess a trailing 7-day window so reclassifications within the
    -- window are fully recomputed (old habit_key row removed, new one
    -- inserted). Threshold changes to dim_habit are not reprocessed here;
    -- see the header note.
    where h.habit_date >= (select least(max(cast(date_key as date)), current_date) - interval 7 day from {{ this }})
        or h.habit_date is null
    {% endif %}

)

select * from final
