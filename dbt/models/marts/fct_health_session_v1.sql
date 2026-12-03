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
--          a trailing window starting 8 days before the target's max date
--          (9 calendar dates inclusive: a 7-day window plus a 1-day
--          lookback, because the overlap dedup in core_sleep_sessions is on
--          started_at intervals, so a session pair straddling midnight can
--          fall in different session_date values, and the extra day keeps
--          both in the window). The window is by session_date, the local
--          date the session starts, so a session and the recording that
--          supersedes it for the same night stay in the same window. Rows
--          currently in the source are emitted with is_active = true; a
--          source row whose target row was soft-deleted and later returns
--          to the source is reactivated the same way. Target rows no
--          longer in the source are emitted with is_active = false (a
--          soft delete -- no rows are physically removed, and no hook
--          runs), regardless of date: the deactivated branch compares
--          against the unwindowed source key set, so a retroactive key
--          change outside the window (e.g. a STAGES recording superseding
--          a CLASSIC session for an old night) deactivates the old row
--          instead of double-counting it. The window start is computed
--          once from the target before any change, so the cutoff cannot
--          shift mid-run. The active branch filters on the effective
--          date_key (coalesce(d.date_key, '1900-01-01')); the deactivated
--          branch deliberately has no date predicate at all (it is
--          unwindowed), so a retroactive key change deactivates
--          regardless of date -- do not "restore" a window filter there.
--          Out-of-spine dates map to the '1900-01-01' sentinel on both
--          sides, so the branches cannot diverge for them. A source row
--          not yet in the target is loaded
--          even if its event date is older than the window (a late-arriving
--          backfill), so backfills are not silently absent until the
--          monthly full refresh. An empty target yields an
--          unbounded window (the coalesce default is '1900-01-01'), so a
--          truncated or reset table reloads all history. Rows predating the
--          is_active column (is_active is null) outside the window are
--          migrated, so a rollout without a full refresh does not silently
--          drop history from metrics; a not_null data test on is_active
--          fails loudly if any NULLs remain. Rows outside the window are
--          migrated to active, EXCEPT future-dated rows, which are migrated
--          to inactive: the facts count events that have happened, so a
--          future row is inactive until its date arrives, when the active
--          branch reactivates it. The watermark is clamped to the current
--          date so a corrupt future session_date cannot permanently advance
--          it, and future-dated rows are excluded from the active branch on
--          both the date_key and the raw session_date (dates beyond the
--          spine map to the '1900-01-01' sentinel, which would otherwise
--          pass the date_key filter). Rows with a null session_date
--          (date_key '1900-01-01') are reprocessed every run. Downstream queries must
--          filter is_active = true; the semantic model does so.
--          Accepted risk: a change to a session older than the window is not
--          picked up until the monthly full refresh (see
--          docs/source/incremental-risk.md).
-- ============================================================================

{{ config(
    materialized = 'incremental',
    unique_key = 'session_key',
    incremental_strategy = 'merge',
    on_schema_change = 'append_new_columns',
) }}

-- Target columns, decided once at compile time. The is_active column is
-- added by on_schema_change AFTER the model SQL runs, so on the first
-- incremental run (rollout) it does not exist yet and must not be
-- referenced; the active branch's reactivation predicate and the
-- migration branch below both consult this list.
{% if is_incremental() %}
{% set target_cols = adapter.get_columns_in_relation(this) | map(attribute='name') | list %}
{% endif %}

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

-- Window start: the trailing window, computed once from the target before
-- any change. On a full refresh the window is unbounded. An empty target
-- yields an unbounded window too: the coalesce default is '1900-01-01', so
-- max() being null (no rows) does not shrink the window to the last 7 days.
-- The 8-day span is 7 days plus a 1-day lookback for session pairs that
-- straddle midnight (see the header comment).
window_start as (

    {% if is_incremental() %}
    select
        least(
            coalesce(max(cast(date_key as date)), cast('1900-01-01' as date)),
            current_date
        ) - interval 8 day as window_start
    from {{ this }}
    {% else %}
    select cast('1900-01-01' as date) as window_start
    {% endif %}

),

-- Current sessions: source rows in the window, active. A source row not
-- yet in the target is also loaded even if its event date is older than
-- the window (a late-arriving backfill), so it is not silently absent
-- until the monthly full refresh. A source row whose target row was
-- soft-deleted (is_active = false) and later returns to the source is
-- reactivated, regardless of date.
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
    {% if is_incremental() %}
    left join {{ this }} as t
        on t.session_key = {{ dbt_utils.generate_surrogate_key(['s.session_kind', 's.session_id']) }}
    {% endif %}
    -- One effective-date predicate on date_key: a source date outside the
    -- dim_date spine maps to the '1900-01-01' sentinel and is reprocessed
    -- every run. The deactivated branch has no date predicate (it is
    -- unwindowed), so the two cannot diverge by a predicate mismatch.
    -- Future-dated rows are excluded (the watermark clamp alone would leave
    -- them active); the future-date exclusion applies to backfills too.
    -- A date beyond the spine maps to the sentinel, which would pass the
    -- date_key filter above, so future rows are also excluded on the raw
    -- session_date; NULL session_date stays included (reprocessed via the
    -- sentinel, as before).
    where cast(coalesce(d.date_key, '1900-01-01') as date) <= current_date
        and (s.session_date is null or s.session_date <= current_date)
        and (
            cast(coalesce(d.date_key, '1900-01-01') as date) >= w.window_start
            or coalesce(d.date_key, '1900-01-01') = '1900-01-01'
            {% if is_incremental() %}
            or t.session_key is null
            {% if 'is_active' in target_cols %}
            or t.is_active = false
            {% endif %}
            {% endif %}
        )

),

-- Unwindowed source keys: every session key present in the source,
-- regardless of date. The deactivated branch compares against this (not
-- the windowed current_sessions), so a source row whose event date moved
-- out of the window is not falsely soft-deleted.
source_keys as (

    select distinct
        {{ dbt_utils.generate_surrogate_key(['session_kind', 'session_id']) }} as session_key
    from sessions

),

final as (

    select * from current_sessions

    {% if is_incremental() %}
    -- Deactivated sessions: target rows no longer in the source (e.g.
    -- superseded by a more robust recording). Compared against the
    -- unwindowed source_keys, not the windowed current_sessions, and
    -- with NO window filter: a retroactive key change outside the window
    -- must deactivate the old row, otherwise the backfill branch loads
    -- the new key while the old one stays active and the night is
    -- double-counted. A source row whose event date moved out of the
    -- window is not falsely soft-deleted either, because it is still in
    -- source_keys (it stays active with its stale date until the monthly
    -- full refresh). Soft-deleted by setting is_active = false; no rows
    -- are physically removed.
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
    left join source_keys as sk on t.session_key = sk.session_key
    where sk.session_key is null
    -- Migration: rows predating the is_active column outside the window are
    -- activated, so a rollout without a full refresh does not silently drop
    -- history from metrics. Future-dated rows (date_key > current_date)
    -- are migrated to INACTIVE, not active: the active branch excludes
    -- future rows, so activating them here would count a session dated
    -- before this PR ships but not one dated after it. A deactivated
    -- future row reactivates automatically when its date arrives, via the
    -- active branch's is_active = false predicate. Without the future arm
    -- a pre-existing future row would be selected by no branch and keep
    -- is_active NULL, failing the not_null data test. Disjoint from the
    -- deactivated branch above (which takes every key absent from the
    -- source, regardless of date) and from the active branch (in the
    -- source, in-window), so no key is emitted twice: only rows still in
    -- the source are migrated (sk is not null). After the first
    -- incremental run there are no NULLs left and this branch is a no-op.
    -- A not_null data test on is_active fails loudly if any NULLs remain.
    -- The column is added by on_schema_change AFTER this SQL runs, so the
    -- branch cannot reference t.is_active when the column does not exist
    -- yet: which WHERE clause to use is decided at compile time from the
    -- target's actual columns (target_cols, set above).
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
        case
            when cast(t.date_key as date) > current_date then false
            else true
        end as is_active
    from {{ this }} as t
    cross join window_start as w
    left join source_keys as sk on t.session_key = sk.session_key
    {% if 'is_active' not in target_cols %}
    where sk.session_key is not null
        and (
            cast(t.date_key as date) < w.window_start
            or cast(t.date_key as date) > current_date
        )
        and t.date_key <> '1900-01-01'
    {% else %}
    where sk.session_key is not null
        and t.is_active is null
        and (
            cast(t.date_key as date) < w.window_start
            or cast(t.date_key as date) > current_date
        )
        and t.date_key <> '1900-01-01'
    {% endif %}
    {% endif %}

)

select * from final
