-- ============================================================================
-- MART LAYER: Habit Dimension (goal master)
-- ============================================================================
-- Purpose: One row per tracked discipline per effective period, carrying the
--          goal targets and thresholds used to evaluate completion on
--          fct_habit_occurrence. Yearly reference rows (a new Notion row per
--          year, distinguished by start_date) keep target/threshold history:
--          the fact resolves each occurrence against the row effective on
--          its date, so a new year's targets are not retroactive. Per the
--          project convention every table carries a single-column unique
--          key, so the primary key is the surrogate habit_period_key,
--          hashed from (habit_key, start_date); habit_key stays the
--          natural/business key the fact resolves on and repeats across
--          periods. Rows without a start date use 1900-01-01 so the hash
--          inputs are never null; the UNKNOWN sentinel carries the literal
--          'UNKNOWN_HABIT' habit_period_key, matching the other dims'
--          sentinel keys. is_active is
--          carried for reporting but never filtered on:
--          a superseded yearly row may be inactive by formula while still
--          governing its period.
--
-- Source: stg_notion__habit_reference
-- Output: One row per habit per effective period (plus an UNKNOWN sentinel)
-- ============================================================================

with
-- Import CTEs: one per upstream model, selected as-is
stg_notion__habit_reference as (

    select
        habit_key,
        page_id,
        habit_name,
        category,
        frequency,
        habit_type,
        source,
        cast(target_pct as numeric(38, 9)) as target_pct,
        cast(threshold as numeric(38, 9)) as threshold,
        coalesce(is_below_threshold, false) as is_below_threshold,
        coalesce(is_active, false) as is_active,
        coalesce(
            cast(start_date as date), cast('1900-01-01' as date)
        ) as start_date,
        cast(end_date as date) as end_date
    from {{ ref('stg_notion__habit_reference') }}

),

-- Transform CTEs: surrogate key over the coalesced start_date
habit_periods as (

    select
        habit_key,
        page_id,
        habit_name,
        category,
        frequency,
        habit_type,
        source,
        target_pct,
        threshold,
        is_below_threshold,
        is_active,
        start_date,
        end_date,
        {{
            dbt_utils.generate_surrogate_key(['habit_key', 'start_date'])
        }} as habit_period_key
    from stg_notion__habit_reference

),

-- Add the UNKNOWN sentinel and shape the output columns
sentinel as (

    select
        'UNKNOWN_HABIT' as habit_key,
        cast(null as string) as page_id,
        'Unknown habit' as habit_name,
        cast(null as string) as category,
        cast(null as string) as frequency,
        cast(null as string) as habit_type,
        cast(null as string) as source,
        cast(null as numeric(38, 9)) as target_pct,
        cast(null as numeric(38, 9)) as threshold,
        false as is_below_threshold,
        false as is_active,
        cast('1900-01-01' as date) as start_date,
        cast(null as date) as end_date,
        'UNKNOWN_HABIT' as habit_period_key

),

final as (

    select
        habit_period_key,
        habit_key,
        page_id as source_id,
        habit_name,
        category,
        frequency,
        habit_type,
        source,
        target_pct,
        threshold,
        is_below_threshold,
        is_active,
        start_date,
        end_date
    from habit_periods
    union all
    select
        habit_period_key,
        habit_key,
        page_id as source_id,
        habit_name,
        category,
        frequency,
        habit_type,
        source,
        target_pct,
        threshold,
        is_below_threshold,
        is_active,
        start_date,
        end_date
    from sentinel

)

select * from final
