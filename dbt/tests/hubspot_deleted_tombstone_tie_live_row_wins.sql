{{
    config(
        enabled = (target.name == 'mock'),
        description = 'A tombstone whose archive time ties the live row must not delete it (issue #195).'
    )
}}

-- A bogus tombstone carries deleted_at = the live row's updated_at (the
-- archived sweep used to stamp every live object, issue #195). The dedup
-- tie-break must prefer the live row over an unmarked tombstone, so a
-- tied engagement must survive in base_hubspot__engagements and a tied
-- contact or company row must survive unflagged in its staging model.
-- A genuine tombstone from the archived sweep carries
-- _from_archive_feed (rev-4) and must win the same tie, flagging the
-- contact/company deleted. Genuinely deleted engagements (deleted_at
-- strictly later than the live updated_at) are still excluded from
-- base, and genuinely deleted contacts/companies stay flagged deleted
-- in staging — all asserted, not just claimed.
-- Contact/company ties are detected on the property timestamp
-- (properties__lastmodifieddate / properties__hs_lastmodifieddate),
-- the column the staging models order by — not on the raw top-level
-- updated_at (rev-3). Returns rows only when a model disagrees.
--
-- The tie rows live in the mock fixtures: meetings id 999000000001,
-- contacts id 999000000002, companies id 999000000003 (unmarked bogus
-- ties), and contacts id 999000000012, companies id 999000000013
-- (marked genuine ties). Each has a live row and a tombstone row with
-- _deleted_at = the live updated_at. The genuine tombstones are
-- meetings id 108304122119, contacts id 82915253677, companies id
-- 26705539111. The live halves of the unmarked ties intentionally
-- survive staging and flow into the mock marts (dim_person,
-- dim_group) as synthetic live rows — that survival is what this
-- test asserts, so count-sensitive mock assertions must expect them.
-- All crafted rows carry a GAPFIX- _dlt_id so fixture
-- regeneration preserves them (a unit test in
-- test_export_mock_seeds.py enforces this); if the tie rows vanish
-- anyway, the no-tied-* guards below fail instead of passing
-- vacuously.

with raw_engagements as (
    select
        id,
        updated_at,
        _deleted,
        _deleted_at,
        _from_archive_feed
    from {{ source('hubspot', 'meetings') }}
    union all
    select
        id,
        updated_at,
        _deleted,
        _deleted_at,
        _from_archive_feed
    from {{ source('hubspot', 'calls') }}
    union all
    select
        id,
        updated_at,
        _deleted,
        _deleted_at,
        _from_archive_feed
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
        and not coalesce(tomb._from_archive_feed, false)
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
    -- The tie is detected on properties__lastmodifieddate, the column
    -- the staging model orders by as updated_at — not on the raw
    -- top-level updated_at. The bogus tombstone's _deleted_at came from
    -- top-level updatedAt, so the tie the model actually sees holds
    -- only if the property timestamp equals it (rev-3); detecting it
    -- here pins the model's real dedup key.
    select live.id as contact_id
    from {{ source('hubspot', 'contacts') }} as live
    inner join {{ source('hubspot', 'contacts') }} as tomb
        on live.id = tomb.id
        and coalesce(tomb._deleted, false)
        and not coalesce(tomb._from_archive_feed, false)
        and cast(live.properties__lastmodifieddate as timestamp)
            = cast(tomb._deleted_at as timestamp)
    where not coalesce(live._deleted, false)
),

marked_tied_contacts as (
    -- Same tie, but the tombstone carries the archive-feed marker
    -- (rev-4): it is a genuine deletion and must win the tie.
    select live.id as contact_id
    from {{ source('hubspot', 'contacts') }} as live
    inner join {{ source('hubspot', 'contacts') }} as tomb
        on live.id = tomb.id
        and coalesce(tomb._deleted, false)
        and coalesce(tomb._from_archive_feed, false)
        and cast(live.properties__lastmodifieddate as timestamp)
            = cast(tomb._deleted_at as timestamp)
    where not coalesce(live._deleted, false)
),

unflagged_marked_tied_contacts as (
    select marked_tied_contacts.contact_id
    from marked_tied_contacts
    left join {{ ref('stg_hubspot__contacts') }} as stg
        on marked_tied_contacts.contact_id = stg.contact_id
        and coalesce(stg.is_deleted, false)
    where stg.contact_id is null
),

flagged_tied_contacts as (
    select tied_contacts.contact_id
    from tied_contacts
    inner join {{ ref('stg_hubspot__contacts') }} as stg
        on tied_contacts.contact_id = stg.contact_id
    where coalesce(stg.is_deleted, false)
),

tied_companies as (
    -- Same as contacts: the tie is detected on
    -- properties__hs_lastmodifieddate, the column the staging model
    -- orders by as updated_at.
    select live.id as company_id
    from {{ source('hubspot', 'companies') }} as live
    inner join {{ source('hubspot', 'companies') }} as tomb
        on live.id = tomb.id
        and coalesce(tomb._deleted, false)
        and not coalesce(tomb._from_archive_feed, false)
        and cast(live.properties__hs_lastmodifieddate as timestamp)
            = cast(tomb._deleted_at as timestamp)
    where not coalesce(live._deleted, false)
),

marked_tied_companies as (
    -- Same tie, but the tombstone carries the archive-feed marker
    -- (rev-4): it is a genuine deletion and must win the tie.
    select live.id as company_id
    from {{ source('hubspot', 'companies') }} as live
    inner join {{ source('hubspot', 'companies') }} as tomb
        on live.id = tomb.id
        and coalesce(tomb._deleted, false)
        and coalesce(tomb._from_archive_feed, false)
        and cast(live.properties__hs_lastmodifieddate as timestamp)
            = cast(tomb._deleted_at as timestamp)
    where not coalesce(live._deleted, false)
),

unflagged_marked_tied_companies as (
    select marked_tied_companies.company_id
    from marked_tied_companies
    left join {{ ref('stg_hubspot__companies') }} as stg
        on marked_tied_companies.company_id = stg.company_id
        and coalesce(stg.is_deleted, false)
    where stg.company_id is null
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
),

no_tied_engagements as (
    select count(*) as row_count from tied_engagements
),

no_tied_contacts as (
    select count(*) as row_count from tied_contacts
),

no_tied_companies as (
    select count(*) as row_count from tied_companies
),

no_marked_tied_contacts as (
    select count(*) as row_count from marked_tied_contacts
),

no_marked_tied_companies as (
    select count(*) as row_count from marked_tied_companies
),

genuine_tombstone_engagement_present as (
    select engagement_id
    from {{ ref('base_hubspot__engagements') }}
    where cast(engagement_id as varchar) = '108304122119'
),

genuine_tombstone_contact_ok as (
    select count(*) as row_count
    from {{ ref('stg_hubspot__contacts') }}
    where cast(contact_id as varchar) = '82915253677'
        and coalesce(is_deleted, false)
),

genuine_tombstone_company_ok as (
    select count(*) as row_count
    from {{ ref('stg_hubspot__companies') }}
    where cast(company_id as varchar) = '26705539111'
        and coalesce(is_deleted, false)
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
    'marked tied contact not flagged deleted',
    cast(contact_id as varchar)
from unflagged_marked_tied_contacts
union all
select
    'marked tied company not flagged deleted',
    cast(company_id as varchar)
from unflagged_marked_tied_companies
union all
select
    'base_hubspot__engagements is empty',
    '0 rows'
where (select empty_base.row_count from empty_base) = 0
union all
select
    'no tied engagement fixtures',
    '0'
where (select no_tied_engagements.row_count from no_tied_engagements) = 0
union all
select
    'no tied contact fixtures',
    '0'
where (select no_tied_contacts.row_count from no_tied_contacts) = 0
union all
select
    'no tied company fixtures',
    '0'
where (select no_tied_companies.row_count from no_tied_companies) = 0
union all
select
    'no marked tied contact fixtures',
    '0'
where (select no_marked_tied_contacts.row_count from no_marked_tied_contacts) = 0
union all
select
    'no marked tied company fixtures',
    '0'
where (select no_marked_tied_companies.row_count from no_marked_tied_companies) = 0
union all
select
    'genuinely deleted engagement still in base',
    cast(engagement_id as varchar)
from genuine_tombstone_engagement_present
union all
select
    'genuine tombstone contact not flagged deleted',
    '82915253677'
where (select genuine_tombstone_contact_ok.row_count from genuine_tombstone_contact_ok) = 0
union all
select
    'genuine tombstone company not flagged deleted',
    '26705539111'
where (select genuine_tombstone_company_ok.row_count from genuine_tombstone_company_ok) = 0
