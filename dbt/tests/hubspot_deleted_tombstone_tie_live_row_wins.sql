{{
    config(
        enabled = (target.name == 'mock'),
        description = 'A tombstone whose archive time ties the live row must not delete it (issue #195).'
    )
}}

-- A bogus tombstone carries deleted_at = the live row's updated_at (the
-- archived sweep used to stamp every live object, issue #195). The dedup
-- tie-break must prefer the live row, so a tied engagement must survive
-- in base_hubspot__engagements and a tied contact or company row must
-- survive unflagged in its staging model. Genuinely deleted engagements
-- (deleted_at strictly later than the live updated_at) are still
-- excluded from base. Returns rows only when a model disagrees.
--
-- The tie rows live in the mock fixtures: meetings id 999000000001,
-- contacts id 999000000002, companies id 999000000003. Each has a live
-- row and a tombstone row with _deleted_at = the live updated_at.

with raw_engagements as (
    select
        id,
        updated_at,
        _deleted,
        _deleted_at
    from {{ source('hubspot', 'meetings') }}
    union all
    select
        id,
        updated_at,
        _deleted,
        _deleted_at
    from {{ source('hubspot', 'calls') }}
    union all
    select
        id,
        updated_at,
        _deleted,
        _deleted_at
    from {{ source('hubspot', 'communications') }}
),

tied_engagements as (
    -- ids with a live row and a tombstone whose deleted_at equals the
    -- live row's updated_at (the bogus-tombstone tie, issue #195)
    select live.id as engagement_id
    from raw_engagements as live
    inner join raw_engagements as tomb
        on live.id = tomb.id
        and coalesce(tomb._deleted, false)
        and cast(live.updated_at as timestamp)
            = cast(tomb._deleted_at as timestamp)
    where not coalesce(live._deleted, false)
),

missing_tied_engagements as (
    select tied_engagements.engagement_id
    from tied_engagements
    left join {{ ref('base_hubspot__engagements') }} as base
        on tied_engagements.engagement_id = base.engagement_id
    where base.engagement_id is null
),

tied_contacts as (
    select live.id as contact_id
    from {{ source('hubspot', 'contacts') }} as live
    inner join {{ source('hubspot', 'contacts') }} as tomb
        on live.id = tomb.id
        and coalesce(tomb._deleted, false)
        and cast(live.updated_at as timestamp)
            = cast(tomb._deleted_at as timestamp)
    where not coalesce(live._deleted, false)
),

flagged_tied_contacts as (
    select tied_contacts.contact_id
    from tied_contacts
    inner join {{ ref('stg_hubspot__contacts') }} as stg
        on tied_contacts.contact_id = stg.contact_id
    where coalesce(stg.is_deleted, false)
),

tied_companies as (
    select live.id as company_id
    from {{ source('hubspot', 'companies') }} as live
    inner join {{ source('hubspot', 'companies') }} as tomb
        on live.id = tomb.id
        and coalesce(tomb._deleted, false)
        and cast(live.updated_at as timestamp)
            = cast(tomb._deleted_at as timestamp)
    where not coalesce(live._deleted, false)
),

flagged_tied_companies as (
    select tied_companies.company_id
    from tied_companies
    inner join {{ ref('stg_hubspot__companies') }} as stg
        on tied_companies.company_id = stg.company_id
    where coalesce(stg.is_deleted, false)
),

empty_base as (
    select count(*) as row_count
    from {{ ref('base_hubspot__engagements') }}
)

select
    'tied engagement missing from base' as check_name,
    cast(engagement_id as varchar) as id
from missing_tied_engagements
union all
select
    'tied contact flagged deleted',
    cast(contact_id as varchar)
from flagged_tied_contacts
union all
select
    'tied company flagged deleted',
    cast(company_id as varchar)
from flagged_tied_companies
union all
select
    'base_hubspot__engagements is empty',
    '0 rows'
where (select empty_base.row_count from empty_base) = 0
