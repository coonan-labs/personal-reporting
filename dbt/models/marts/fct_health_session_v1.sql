-- ============================================================================
-- MART LAYER: Health Session Fact
-- ============================================================================
-- Purpose: One row per health session (sleep or exercise), unioning both core
--          entities and disambiguating by session_kind. Sleep flags collapse
--          into sleep_type.
--
-- Sources: core_sleep_sessions, core_exercise_sessions, dim_date
-- Output: One row per sleep or exercise session
-- Incremental: soft-delete on session_key. Each incremental run reprocesses
--          a trailing 7-day window (by session_date, the local date the
--          session starts, so a session and the recording that supersedes
--          it for the same night stay in the same window). Rows currently
--          in the source are emitted with is_active = true; target rows in
--          the window that are no longer in the source are emitted with
--          is_active = false (a soft delete -- no rows are physically
--          removed, and no hook runs). The window start is computed once
--          from the target before any change, so the cutoff cannot shift
--          mid-run, and the active and deactivated branches use the same
--          window and the same null/sentinel handling, so they cannot
--          diverge. The watermark is clamped to the current date so a
--          corrupt future session_date cannot permanently advance it.
--          Rows with a null session_date (date_key '1900-01-01') are
--          reprocessed every run. Downstream queries must filter
--          is_active = true; the semantic model does so.
--          Accepted risk: a change to a session older than the 7-day window
--          is not picked up until the monthly full refresh (see
--          docs/source/incremental-risk.md).
-- ============================================================================

{{ config(
    materialized = 'incremental',
    unique_key = 'session_key',
    incremental_strategy = 'merge',
    on_schema_change = 'append_new_columns',
) }}

with
-- Import CTEs: one per upstream model, selected as-is
core_sleep_sessions as (

    select
        session_id,
        session_date,
        started_at,
        ended_at,
        is_main_sleep,
        duration_minutes,
        asleep_minutes,
        provider
    from {{ ref('core_sleep_sessions') }}

),

core_exercise_sessions as (

    select
        session_id,
        started_at,
        ended_at,
        exercise_type,
        activity_name,
        active_duration_minutes,
        calories_kcal,
        distance_meters,
        pace_seconds_per_meter,
        step_count,
        provider
    from {{ ref('core_exercise_sessions') }}

),

dim_date as (

    select
        date_key,
        date_day
    from {{ ref('dim_date', v=1) }}

),

-- Transform CTEs: align both session types to a shared column contract
sleep_sessions as (

    select
        'SLEEP' as session_kind,
        cast(session_id as string) as session_id,
        cast(session_date as date) as session_date,
        cast(started_at as timestamp) as started_at,
        cast(ended_at as timestamp) as ended_at,
        case
            when is_main_sleep then 'MAIN'
            else 'OTHER'
        end as sleep_type,
        cast(duration_minutes as numeric(38, 9)) as duration_minutes,
        cast(asleep_minutes as bigint) as asleep_minutes,
        cast(null as string) as exercise_type,
        cast(null as string) as activity_name,
        cast(null as numeric(38, 9)) as active_duration_minutes,
        cast(null as bigint) as calories_kcal,
        cast(null as numeric(38, 9)) as distance_meters,
        cast(null as numeric(38, 9)) as pace_seconds_per_meter,
        cast(null as bigint) as step_count,
        provider
    from core_sleep_sessions

),

exercise_sessions as (

    select
        'EXERCISE' as session_kind,
        cast(session_id as string) as session_id,
        cast(started_at as date) as session_date,
        cast(started_at as timestamp) as started_at,
        cast(ended_at as timestamp) as ended_at,
        'NOT_APPLICABLE' as sleep_type,
        cast(active_duration_minutes as numeric(38, 9)) as duration_minutes,
        cast(null as bigint) as asleep_minutes,
        exercise_type,
        activity_name,
        cast(active_duration_minutes as numeric(38, 9)) as active_duration_minutes,
        cast(calories_kcal as bigint) as calories_kcal,
        cast(distance_meters as numeric(38, 9)) as distance_meters,
        cast(pace_seconds_per_meter as numeric(38, 9)) as pace_seconds_per_meter,
        cast(step_count as bigint) as step_count,
        provider
    from core_exercise_sessions

),

sessions as (

    select * from sleep_sessions
    union all
    select * from exercise_sessions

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

-- Current sessions: source rows in the window, active
current_sessions as (

    select
        {{ dbt_utils.generate_surrogate_key(['s.session_kind', 's.session_id']) }} as session_key,
        coalesce(d.date_key, '1900-01-01') as date_key,
        s.session_kind,
        s.session_id,
        s.sleep_type,
        s.started_at,
        s.ended_at,
        s.duration_minutes,
        s.asleep_minutes,
        s.exercise_type,
        s.activity_name,
        s.active_duration_minutes,
        s.calories_kcal,
        s.distance_meters,
        s.pace_seconds_per_meter,
        s.step_count,
        s.provider,
        true as is_active
    from sessions as s
    left join dim_date as d on s.session_date = d.date_day
    cross join window_start as w
    where s.session_date >= w.window_start
        or s.session_date is null

),

final as (

    select * from current_sessions

    {% if is_incremental() %}
    -- Deactivated sessions: target rows in the window that are no longer in
    -- the source (e.g. superseded by a more robust recording). Soft-deleted
    -- by setting is_active = false; no rows are physically removed.
    union all
    select
        t.session_key,
        t.date_key,
        t.session_kind,
        t.session_id,
        t.sleep_type,
        t.started_at,
        t.ended_at,
        t.duration_minutes,
        t.asleep_minutes,
        t.exercise_type,
        t.activity_name,
        t.active_duration_minutes,
        t.calories_kcal,
        t.distance_meters,
        t.pace_seconds_per_meter,
        t.step_count,
        t.provider,
        false as is_active
    from {{ this }} as t
    cross join window_start as w
    left join current_sessions as c on t.session_key = c.session_key
    where c.session_key is null
        and (
            cast(t.date_key as date) >= w.window_start
            or t.date_key = '1900-01-01'
        )
    {% endif %}

)

select * from final
