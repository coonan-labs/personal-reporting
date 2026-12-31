{{
    config(
        enabled = (target.name == 'mock'),
        description = 'Yearly habit reference rows resolve completion by period.'
    )
}}

-- Singular test: yearly reference rows for Prayer Minutes (fixture:
-- threshold 15 from 2023-02-01 to 2024-12-31, inactive by formula;
-- threshold 25 from 2025-01-01) must resolve each weekly occurrence
-- against the row effective on its date, with exactly one fact row per
-- occurrence (no fanout from the two dim_habit rows):
-- 2024-12-30, 20 minutes: complete under the 2023-2024 threshold (15),
--   even though that reference row is inactive.
-- 2025-01-06, 20 minutes: incomplete under the 2025 threshold (25).
-- 2025-01-13, 25 minutes: complete under the 2025 threshold (25).
-- Returns rows only when the model disagrees.

with test_cases as (

    select * from (
        values
            (cast('2024-12-30' as date), 20, true),
            (cast('2025-01-06' as date), 20, false),
            (cast('2025-01-13' as date), 25, true)
    ) as t (habit_date, habit_value, expected_is_complete)

),

actual as (

    select
        cast(date_key as date) as habit_date,
        cast(habit_value as integer) as habit_value,
        is_complete,
        count(*) over (partition by date_key) as occurrence_rows
    from {{ ref('fct_habit_occurrence', v=1) }}
    where habit_key = 'prayer_minutes'
        and is_active

)

select
    tc.habit_date,
    tc.habit_value,
    tc.expected_is_complete,
    a.is_complete as actual_is_complete,
    a.occurrence_rows
from test_cases as tc
left join actual as a
    on tc.habit_date = a.habit_date
    and tc.habit_value = a.habit_value
where a.habit_date is null
    or a.is_complete is distinct from tc.expected_is_complete
    or a.occurrence_rows <> 1
