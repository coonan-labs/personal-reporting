-- ============================================================================
-- MART LAYER: Habit Occurrence Fact
-- ============================================================================
-- Purpose: One row per habit occurrence per tracking period, with completion
--          resolved against the dim_habit row effective on the occurrence
--          date (yearly reference rows: latest start_date <= habit_date,
--          respecting end_date; occurrences before the earliest start_date
--          fall back to the earliest row).
--
-- Sources: int_habits (occurrences), dim_habit (goal rules), dim_date (keys)
-- Output: One row per habit occurrence
-- Incremental: soft-delete on habit_occurrence_key. Each incremental run
--          reprocesses a trailing window starting 14 days before the
--          target's max date (15 calendar dates inclusive: a 7-day window
--          plus up to a week of week-bucket lag, because community habit
--          dates are week starts -- an engagement up to 6 days inside the
--          window can bucket to a habit_date outside a 7-day window). Rows
--          currently in the source are emitted with
--          is_active = true; a source row whose target row was soft-deleted
--          and later returns to the source is reactivated the same way.
--          Target rows no longer in the source are emitted with
--          is_active = false (a soft delete -- no rows are physically
--          removed, and no hook runs), regardless of date: the deactivated
--          branch compares against the unwindowed source key set, so a
--          reclassification that changes habit_key (e.g. met_1to1 to
--          met_group) on an old engagement deactivates the orphaned old
--          occurrence instead of double-counting it. The window start is
--          computed once from the target before any change, so the cutoff
--          cannot shift mid-run. The active branch filters on the effective
--          date_key (coalesce(d.date_key, '1900-01-01')); the deactivated
--          branch deliberately has no date predicate at all (it is
--          unwindowed), so a retroactive key change deactivates
--          regardless of date -- do not "restore" a window filter there.
--          Out-of-spine dates map to the '1900-01-01' sentinel on both
--          sides, so the branches cannot diverge for them. A source row
--          not yet in the target is loaded even if its habit_date is older than the
--          window (a late-arriving backfill), so backfills are not silently
--          absent until the monthly full refresh. An empty target yields an
--          unbounded window (the coalesce default is '1900-01-01'), so a
--          truncated or reset table reloads all history. Rows predating the
--          is_active column (is_active is null) outside the window are
--          migrated, so a rollout without a full refresh does not silently
--          drop history from metrics; a not_null data test on is_active
--          fails loudly if any NULLs remain. Rows outside the window are
--          migrated to active, EXCEPT future-dated rows, which are migrated
--          to inactive: the facts count events that have happened, so a
--          future row is inactive until its date arrives, when the active
--          branch reactivates it. The watermark is max(date_key), which is
--          the habit_date (the '1900-01-01' sentinel is a minimum, so it
--          cannot skew max()), clamped to the current date so a corrupt
--          future habit_date cannot permanently advance it, and
--          future-dated rows are excluded from the active branch on both
--          the date_key and the raw habit_date (dates beyond the spine map
--          to the '1900-01-01' sentinel, which would otherwise pass the
--          date_key filter). Rows with a null habit_date (date_key
--          '1900-01-01') are reprocessed every run. Downstream queries must filter
--          is_active = true; the semantic model does so.
--          Accepted risk: a dim_habit reference row added or changed after
--          occurrences in its effective period were loaded (outside the
--          trailing 14-day window) leaves those occurrences' is_complete
--          stale until the monthly full refresh (see
--          docs/source/incremental-risk.md). Yearly rows added before
--          their start_date are not retroactive: each occurrence resolves
--          against the row effective on its own date.
-- ============================================================================

{{ config(
    materialized = 'incremental',
    unique_key = 'habit_occurrence_key',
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
        is_below_threshold,
        start_date,
        end_date
    from {{ ref('dim_habit', v=1) }}

),

-- Effective goal rule per occurrence: dim_habit carries one row per habit
-- per effective period (yearly reference rows), so the join must pick
-- exactly one. Preference order: (1) the row effective on habit_date --
-- latest start_date <= habit_date with end_date null or >= habit_date;
-- (2) the latest row that started on/before habit_date but has ended (a
-- gap after an end_date keeps the last known rule rather than UNKNOWN);
-- (3) the earliest future row, so occurrences before the earliest
-- start_date keep resolving against the earliest rule as they did when
-- dim_habit was one row per habit. A null habit_date resolves against the
-- earliest row. is_active is deliberately not filtered: a superseded
-- yearly row may be inactive by formula while governing its period.
ranked_habit_rules as (

    select
        h.habit_key as habit_occurrence_key,
        g.habit_key,
        g.habit_type,
        g.threshold,
        g.is_below_threshold,
        row_number() over (
            partition by h.habit_key
            order by
                case
                    when g.start_date <= h.effective_date
                        and (g.end_date is null or h.effective_date <= g.end_date)
                        then 0
                    when g.start_date <= h.effective_date
                        then 1
                    else 2
                end asc,
                case
                    when g.start_date <= h.effective_date
                        then g.start_date
                end desc,
                g.start_date asc
        ) as rule_rank
    from (
        select
            habit_key,
            habit,
            coalesce(habit_date, cast('1900-01-01' as date)) as effective_date
        from int_habits
    ) as h
    inner join dim_habit as g on h.habit = g.habit_key

),

effective_habit_rule as (

    select
        habit_occurrence_key,
        habit_key,
        habit_type,
        threshold,
        is_below_threshold
    from ranked_habit_rules
    where rule_rank = 1

),

dim_date as (

    select
        date_key,
        date_day
    from {{ ref('dim_date', v=1) }}

),

-- Window start: the trailing 14-day window, computed once from the target
-- before any change. On a full refresh the window is unbounded. An empty
-- target yields an unbounded window too: the coalesce default is
-- '1900-01-01', so max() being null (no rows) does not shrink the window
-- to the last 14 days. The 14 days are the 7-day window plus up to a week
-- of week-bucket lag (community habit dates are week starts).
window_start as (

    {% if is_incremental() %}
    select
        least(
            coalesce(max(cast(date_key as date)), cast('1900-01-01' as date)),
            current_date
        ) - interval 14 day as window_start
    from {{ this }}
    {% else %}
    select cast('1900-01-01' as date) as window_start
    {% endif %}

),

-- Current occurrences: source rows in the window, active. A source row not
-- yet in the target is also loaded even if its habit_date is older than
-- the window (a late-arriving backfill), so it is not silently absent
-- until the monthly full refresh. A source row whose target row was
-- soft-deleted (is_active = false) and later returns to the source is
-- reactivated, regardless of date.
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
    left join effective_habit_rule as g on h.habit_key = g.habit_occurrence_key
    left join dim_date as d on h.habit_date = d.date_day
    cross join window_start as w
    {% if is_incremental() %}
    left join {{ this }} as t on t.habit_occurrence_key = h.habit_key
    {% endif %}
    -- One effective-date predicate on date_key: a source date outside the
    -- dim_date spine maps to the '1900-01-01' sentinel and is reprocessed
    -- every run. The deactivated branch has no date predicate (it is
    -- unwindowed), so the two cannot diverge by a predicate mismatch.
    -- Future-dated rows are excluded (the watermark clamp alone would leave
    -- them active); the future-date exclusion applies to backfills too.
    -- A date beyond the spine maps to the sentinel, which would pass the
    -- date_key filter above, so future rows are also excluded on the raw
    -- habit_date; NULL habit_date stays included (reprocessed via the
    -- sentinel, as before).
    where cast(coalesce(d.date_key, '1900-01-01') as date) <= current_date
        and (h.habit_date is null or h.habit_date <= current_date)
        and (
            cast(coalesce(d.date_key, '1900-01-01') as date) >= w.window_start
            or coalesce(d.date_key, '1900-01-01') = '1900-01-01'
            {% if is_incremental() %}
            or t.habit_occurrence_key is null
            {% if 'is_active' in target_cols %}
            or t.is_active = false
            {% endif %}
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
    -- Deactivated occurrences: target rows no longer in the source (e.g. a
    -- reclassified habit whose habit_key changed). Compared against the
    -- unwindowed source_keys, not the windowed current_occurrences, and
    -- with NO window filter: a retroactive key change outside the window
    -- must deactivate the old occurrence, otherwise the backfill branch
    -- loads the new key while the old one stays active and the habit is
    -- double-counted. A source row whose habit_date moved out of the
    -- window is not falsely soft-deleted either, because it is still in
    -- source_keys (it stays active with its stale date until the monthly
    -- full refresh). Soft-deleted by setting is_active = false; no rows
    -- are physically removed.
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
    left join source_keys as sk on t.habit_occurrence_key = sk.habit_occurrence_key
    where sk.habit_occurrence_key is null
    -- Migration: rows predating the is_active column outside the window are
    -- activated, so a rollout without a full refresh does not silently drop
    -- history from metrics. Future-dated rows (date_key > current_date)
    -- are migrated to INACTIVE, not active: the active branch excludes
    -- future rows, so activating them here would count an occurrence
    -- dated before this PR ships but not one dated after it. A deactivated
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
        t.habit_occurrence_key,
        t.date_key,
        t.habit_key,
        t.habit_period,
        t.source_id,
        t.habit_value,
        t.is_complete,
        case
            when cast(t.date_key as date) > current_date then false
            else true
        end as is_active
    from {{ this }} as t
    cross join window_start as w
    left join source_keys as sk on t.habit_occurrence_key = sk.habit_occurrence_key
    {% if 'is_active' not in target_cols %}
    where sk.habit_occurrence_key is not null
        and (
            cast(t.date_key as date) < w.window_start
            or cast(t.date_key as date) > current_date
        )
        and t.date_key <> '1900-01-01'
    {% else %}
    where sk.habit_occurrence_key is not null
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
