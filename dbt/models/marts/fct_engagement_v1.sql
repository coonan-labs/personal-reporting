-- ============================================================================
-- MART LAYER: Engagement Fact
-- ============================================================================
-- Purpose: Relationship-maintenance bridge fact, one row per engagement-contact
--          association, with date, person, and group keys.
--
-- Sources: stg_hubspot__engagements, stg_hubspot__engagement_contacts,
--          stg_hubspot__contacts, dim_date
-- Output: One row per engagement-contact association
-- Incremental: soft-delete on engagement_key. Each incremental run
--          reprocesses a trailing 7-day window (by occurred_at date, so an
--          engagement and its associations stay in the same window). Rows
--          currently in the source are emitted with is_active = true; a
--          source row whose target row was soft-deleted and later returns
--          to the source is reactivated the same way. Target rows no
--          longer in the source are emitted with is_active = false (a
--          soft delete -- no rows are physically removed, and no hook
--          runs), regardless of date: the deactivated branch compares
--          against the unwindowed source key set, so a retroactive key
--          change outside the window (e.g. a contact swapped on an old
--          engagement) deactivates the old association instead of
--          double-counting it. Because an engagement in the window
--          is fully recomputed, all its association rows are re-derived with
--          the current associate_count and engagement_kind, not just the new
--          row. Outside the window only the new association key is loaded
--          (a backfill); sibling rows keep their old associate_count /
--          engagement_kind until the monthly full refresh, so the same
--          engagement can briefly carry inconsistent degenerate fields.
--          The window start is computed once from the target before any
--          change, so the cutoff cannot shift mid-run. The active branch
--          filters on the effective date_key (coalesce(d.date_key,
--          '1900-01-01')); the deactivated branch deliberately has no date
--          predicate at all (it is unwindowed), so a retroactive key
--          change deactivates regardless of date -- do not "restore" a
--          window filter there. Out-of-spine dates map to the
--          '1900-01-01' sentinel on both sides, so the branches cannot
--          diverge for them. A source row not yet in the
--          target is loaded even if its occurred_at is older than the window
--          (a late-arriving backfill), so backfills are not silently absent
--          until the monthly full refresh. An empty target yields an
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
--          the occurred_at date (the '1900-01-01' sentinel is a minimum, so
--          it cannot skew max()), clamped to the current date so a corrupt
--          future occurred_at cannot permanently advance it, and
--          future-dated rows are excluded from the active branch on both
--          the date_key and the raw occurred_at (dates beyond the spine map
--          to the '1900-01-01' sentinel, which would otherwise pass the
--          date_key filter). Rows with a null occurred_at (date_key
--          '1900-01-01') are reprocessed every run. Downstream queries must filter
--          is_active = true; the semantic model does so.
--          Accepted risk: an association change to an engagement older than
--          the 7-day window is not picked up until the monthly full refresh
--          (see docs/source/incremental-risk.md).
-- ============================================================================

{{ config(
    materialized = 'incremental',
    unique_key = 'engagement_key',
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
stg_hubspot__engagements as (

    select
        engagement_id,
        engagement_type,
        occurred_at,
        is_synchronous
    from {{ ref('stg_hubspot__engagements') }}

),

stg_hubspot__engagement_contacts as (

    select
        engagement_id,
        contact_id
    from {{ ref('stg_hubspot__engagement_contacts') }}

),

stg_hubspot__contacts as (

    select
        contact_id,
        company_id
    from {{ ref('stg_hubspot__contacts') }}

),

dim_date as (

    select
        date_key,
        date_day
    from {{ ref('dim_date', v=1) }}

),

-- Transform CTEs: derive association counts and resolve all foreign keys
engagement_contact_counts as (

    select
        engagement_id,
        cast(count(contact_id) as bigint) as associate_count
    from stg_hubspot__engagement_contacts
    group by engagement_id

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

-- Current associations: source rows in the window, active. A source row
-- not yet in the target is also loaded even if its occurred_at is older
-- than the window (a late-arriving backfill), so it is not silently
-- absent until the monthly full refresh. A source row whose target row
-- was soft-deleted (is_active = false) and later returns to the source
-- is reactivated, regardless of date.
current_associations as (

    select
        {{ dbt_utils.generate_surrogate_key(['e.engagement_id', 'ec.contact_id']) }} as engagement_key,
        coalesce(d.date_key, '1900-01-01') as date_key,
        case
            when ec.contact_id is not null
                then {{ dbt_utils.generate_surrogate_key(['ec.contact_id']) }}
            else 'UNKNOWN_PERSON'
        end as person_key,
        case
            when ct.company_id is not null
                then {{ dbt_utils.generate_surrogate_key(['ct.company_id']) }}
            else 'UNKNOWN_GROUP'
        end as group_key,
        cast(e.engagement_id as string) as engagement_id,
        e.engagement_type,
        e.is_synchronous,
        coalesce(cc.associate_count, 0) as associate_count,
        case
            when cc.associate_count = 1 then '1to1'
            when cc.associate_count >= 2 then 'group'
            else 'unspecified'
        end as engagement_kind,
        true as is_active
    from stg_hubspot__engagements as e
    left join stg_hubspot__engagement_contacts as ec on e.engagement_id = ec.engagement_id
    left join engagement_contact_counts as cc on e.engagement_id = cc.engagement_id
    left join stg_hubspot__contacts as ct on ec.contact_id = ct.contact_id
    left join dim_date as d on cast(e.occurred_at as date) = d.date_day
    cross join window_start as w
    {% if is_incremental() %}
    left join {{ this }} as t
        on t.engagement_key = {{ dbt_utils.generate_surrogate_key(['e.engagement_id', 'ec.contact_id']) }}
    {% endif %}
    -- One effective-date predicate on date_key: a source date outside the
    -- dim_date spine maps to the '1900-01-01' sentinel and is reprocessed
    -- every run. The deactivated branch has no date predicate (it is
    -- unwindowed), so the two cannot diverge by a predicate mismatch.
    -- Future-dated rows are excluded (the watermark clamp alone would leave
    -- them active); the future-date exclusion applies to backfills too.
    -- A date beyond the spine maps to the sentinel, which would pass the
    -- date_key filter above, so future rows are also excluded on the raw
    -- occurred_at; NULL occurred_at stays included (reprocessed via the
    -- sentinel, as before).
    where cast(coalesce(d.date_key, '1900-01-01') as date) <= current_date
        and (e.occurred_at is null or cast(e.occurred_at as date) <= current_date)
        and (
            cast(coalesce(d.date_key, '1900-01-01') as date) >= w.window_start
            or coalesce(d.date_key, '1900-01-01') = '1900-01-01'
            {% if is_incremental() %}
            or t.engagement_key is null
            {% if 'is_active' in target_cols %}
            or t.is_active = false
            {% endif %}
            {% endif %}
        )

),

-- Unwindowed source keys: every engagement key present in the source,
-- regardless of date. The deactivated branch compares against this (not
-- the windowed current_associations), so a source row whose occurred_at
-- moved out of the window is not falsely soft-deleted.
source_keys as (

    select distinct
        {{ dbt_utils.generate_surrogate_key(['e.engagement_id', 'ec.contact_id']) }} as engagement_key
    from stg_hubspot__engagements as e
    left join stg_hubspot__engagement_contacts as ec on e.engagement_id = ec.engagement_id

),

final as (

    select * from current_associations

    {% if is_incremental() %}
    -- Deactivated associations: target rows no longer in the source (e.g.
    -- a contact removed from or swapped on an engagement). Compared
    -- against the unwindowed source_keys, not the windowed
    -- current_associations, and with NO window filter: a retroactive key
    -- change outside the window must deactivate the old association,
    -- otherwise the backfill branch loads the new key while the old one
    -- stays active and the contact is double-counted. A source row whose
    -- occurred_at moved out of the window is not falsely soft-deleted
    -- either, because it is still in source_keys (it stays active with
    -- its stale date until the monthly full refresh). Soft-deleted by
    -- setting is_active = false; no rows are physically removed.
    union all
    select
        t.engagement_key,
        t.date_key,
        t.person_key,
        t.group_key,
        t.engagement_id,
        t.engagement_type,
        t.is_synchronous,
        t.associate_count,
        t.engagement_kind,
        false as is_active
    from {{ this }} as t
    left join source_keys as sk on t.engagement_key = sk.engagement_key
    where sk.engagement_key is null
    -- Migration: rows predating the is_active column outside the window are
    -- activated, so a rollout without a full refresh does not silently drop
    -- history from metrics. Future-dated rows (date_key > current_date)
    -- are migrated to INACTIVE, not active: the active branch excludes
    -- future rows, so activating them here would count a meeting scheduled
    -- before this PR ships but not one scheduled after it. A deactivated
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
        t.engagement_key,
        t.date_key,
        t.person_key,
        t.group_key,
        t.engagement_id,
        t.engagement_type,
        t.is_synchronous,
        t.associate_count,
        t.engagement_kind,
        case
            when cast(t.date_key as date) > current_date then false
            else true
        end as is_active
    from {{ this }} as t
    cross join window_start as w
    left join source_keys as sk on t.engagement_key = sk.engagement_key
    {% if 'is_active' not in target_cols %}
    where sk.engagement_key is not null
        and (
            cast(t.date_key as date) < w.window_start
            or cast(t.date_key as date) > current_date
        )
        and t.date_key <> '1900-01-01'
    {% else %}
    where sk.engagement_key is not null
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
