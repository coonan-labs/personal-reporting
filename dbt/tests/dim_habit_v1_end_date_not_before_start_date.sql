{{
    config(
        description = 'Habit reference end_date must not precede start_date.'
    )
}}

-- Singular test: a Notion typo setting a yearly reference row's end
-- before its start would silently corrupt the effective-period record.
-- Resolution itself picks the latest start_date on/before the
-- occurrence date regardless of end_date, so this guards the reference
-- data at build time on every target. Returns rows only on violation.

select
    habit_period_key,
    habit_key,
    start_date,
    end_date
from {{ ref('dim_habit', v=1) }}
where end_date is not null
    and end_date < start_date
