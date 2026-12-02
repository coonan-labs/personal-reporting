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
--          currently in the source are emitted with is_active = true; target
--          rows in the window that are no longer in the source are emitted
--          with is_active = false (a soft delete -- no rows are physically
--          removed, and no hook runs). Because an engagement in the window
--          is fully recomputed, all its association rows are re-derived with
--          the current associate_count and engagement_kind, not just the new
--          row. The window start is computed once from the target before any
--          change, so the cutoff cannot shift mid-run, and the active and
--          deactivated branches use the same window and the same
--          null/sentinel handling, so they cannot diverge. The watermark is
--          max(date_key), which is the occurred_at date (the '1900-01-01'
--          sentinel is a minimum, so it cannot skew max()), clamped to the
--          current date so a corrupt future occurred_at cannot permanently
--          advance it. Rows with a null occurred_at (date_key '1900-01-01')
--          are reprocessed every run. Downstream queries must filter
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

-- Current associations: source rows in the window, active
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
    where cast(e.occurred_at as date) >= w.window_start
        or e.occurred_at is null

),

final as (

    select * from current_associations

    {% if is_incremental() %}
    -- Deactivated associations: target rows in the window that are no longer
    -- in the source (e.g. a contact removed from an engagement). Soft-deleted
    -- by setting is_active = false; no rows are physically removed.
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
    cross join window_start as w
    left join current_associations as c on t.engagement_key = c.engagement_key
    where c.engagement_key is null
        and (
            cast(t.date_key as date) >= w.window_start
            or t.date_key = '1900-01-01'
        )
    {% endif %}

)

select * from final
