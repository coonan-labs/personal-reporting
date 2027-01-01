{{
    config(
        enabled = (target.name == 'mock'),
        description = 'Yearly habit reference rows resolve completion by period.'
    )
}}

-- Singular test: yearly reference rows must resolve each weekly
-- occurrence against the row effective on its date, with exactly one
-- fact row per occurrence (no fanout from multiple dim_habit rows).
--
-- Prayer Minutes (threshold 15 from 2023-02-01 to 2024-12-31, inactive
-- by formula; threshold 25 from 2025-01-01):
-- 2023-01-02, 20 minutes: before the earliest start_date, falls back to
--   the earliest row (15), so complete. A null habit_date coalesces to
--   1900-01-01 and takes this same earliest-row branch; no fixture
--   source produces a null habit_date (weekly staging drops dateless
--   pages), so the branch is covered here rather than by a null row.
-- 2024-12-30, 20 minutes: complete under the 2023-2024 threshold (15),
--   even though that reference row is inactive.
-- 2025-01-06, 20 minutes: incomplete under the 2025 threshold (25).
-- 2025-01-13, 25 minutes: complete under the 2025 threshold (25).
--
-- Screen Minutes (below-threshold; threshold 3000 from 2023-02-01 with
-- end_date null, superseded by threshold 1000 from 2025-01-01 to
-- 2025-12-31 -- the overlapping shape where the superseded row is left
-- open, as in the 2027 rollout):
-- 2025-06-02, 2000 minutes: the newer row wins over the older
--   open-ended row, so incomplete (2000 > 1000).
-- 2026-01-05, 2000 minutes: gap after the newer row's end_date keeps
--   the last started rule (1000), so still incomplete -- it must not
--   revert to the older open-ended row (3000).
--
-- Returns rows only when the model disagrees.

with test_cases as (

    select * from (
        values
            ('prayer_minutes', cast('2023-01-02' as date), 20, true),
            ('prayer_minutes', cast('2024-12-30' as date), 20, true),
            ('prayer_minutes', cast('2025-01-06' as date), 20, false),
            ('prayer_minutes', cast('2025-01-13' as date), 25, true),
            ('screen_minutes', cast('2025-06-02' as date), 2000, false),
            ('screen_minutes', cast('2026-01-05' as date), 2000, false)
    ) as t (habit_key, habit_date, habit_value, expected_is_complete)

),

actual as (

    select
        habit_key,
        cast(date_key as date) as habit_date,
        cast(habit_value as integer) as habit_value,
        is_complete,
        count(*) over (partition by habit_key, date_key) as occurrence_rows
    from {{ ref('fct_habit_occurrence', v=1) }}
    where habit_key in ('prayer_minutes', 'screen_minutes')
        and is_active

)

select
    tc.habit_key,
    tc.habit_date,
    tc.habit_value,
    tc.expected_is_complete,
    a.is_complete as actual_is_complete,
    a.occurrence_rows
from test_cases as tc
left join actual as a
    on tc.habit_key = a.habit_key
    and tc.habit_date = a.habit_date
    and tc.habit_value = a.habit_value
where a.habit_date is null
    or a.is_complete is distinct from tc.expected_is_complete
    or a.occurrence_rows <> 1
