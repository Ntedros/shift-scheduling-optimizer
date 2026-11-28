"""Tests for the rule checker, the optimizer and the baseline. Run with: pytest"""

import copy

import pytest

from baseline import greedy_schedule
from optimizer import solve
from roster import (
    Problem,
    Staff,
    build_slots,
    evaluate,
    load_problem,
    rest_window_slots,
)


@pytest.fixture(scope="module")
def problem():
    return load_problem()


@pytest.fixture(scope="module")
def optimized(problem):
    return solve(problem, time_limit=30, workers=4)


def tiny_problem(rest_hours=36, **staff_overrides) -> Problem:
    """One week, one shift needed at a time, so schedules are easy to write by hand."""
    config = {
        "start_date": "2026-01-05",
        "weeks": 1,
        "shifts": [
            {"code": "D", "name": "Day", "start": "07:00", "hours": 8},
            {"code": "E", "name": "Evening", "start": "15:00", "hours": 8},
            {"code": "N", "name": "Night", "start": "23:00", "hours": 8},
        ],
        "staff_needed": {
            "weekday": {"D": 1, "E": 1, "N": 1},
            "weekend": {"D": 1, "E": 1, "N": 1},
        },
        "certified_needed_per_shift": 0,
        "rules": {
            "standard_weekly_hours": 40,
            "overtime_multiplier": 1.5,
            "weekly_rest_hours": rest_hours,
            "no_back_to_back_shifts": True,
            "max_consecutive_days": 6,
            "full_time_guaranteed_hours": 40,
        },
        "penalties": {
            "uncovered_shift": 10**6,
            "missing_certified_staff": 10**6,
            "disliked_shift": 1,
            "quick_return": 1,
        },
    }
    staff = [
        Staff(name="A", type="casual", wage=20.0, certified=True, **staff_overrides)
    ]
    return Problem(config, staff, build_slots(config))


def only(slots_for_a: list[int], p: Problem) -> dict:
    return {s.index: (["A"] if s.index in slots_for_a else []) for s in p.slots}


# ----------------------------------------------------------------- data and rule checker
def test_slots_follow_weekday_and_weekend_needs(problem):
    assert len(problem.slots) == 14 * 3
    saturday_day = next(
        s for s in problem.slots if s.date.weekday() == 5 and s.code == "D"
    )
    monday_day = next(
        s for s in problem.slots if s.date.weekday() == 0 and s.code == "D"
    )
    assert saturday_day.needed == 3 and monday_day.needed == 2


def test_rest_window_rounds_up_to_whole_shifts():
    assert (
        rest_window_slots(tiny_problem(36)) == 5
    )  # 36 h needs 40 h of empty 8-hour slots
    assert rest_window_slots(tiny_problem(24)) == 3


def test_overtime_and_cost_math():
    p = tiny_problem(rest_hours=24)
    # six day shifts in one week = 48 h -> 8 h overtime
    result = evaluate(p, only([0, 3, 6, 9, 12, 15], p))
    a = result["staff"]["A"]
    assert a["hours_by_week"] == [48] and a["overtime_hours"] == 8
    assert a["cost"] == pytest.approx(20 * 48 + 0.5 * 20 * 8)


@pytest.mark.parametrize(
    "slots, overrides, expected",
    [
        ([0, 1], {}, "more than one shift"),
        ([2, 3], {}, "back-to-back"),
        ([0, 3, 6, 9, 12, 15, 20], {}, "no 36-hour rest"),  # longest break is 32 h
        ([0], {"no_shifts": ["D"]}, "unavailable"),
        ([0, 3, 6], {"max_weekly_hours": 16}, "over their 16 h limit"),
        ([0], {"min_weekly_hours": 16}, "under their 16 h minimum"),
    ],
)
def test_rule_checker_catches_each_problem(slots, overrides, expected):
    p = tiny_problem(**overrides)
    result = evaluate(p, only(slots, p))
    assert any(expected in v for v in result["violations"]), result["violations"]


def test_rule_checker_flags_uncovered_shifts():
    p = tiny_problem()
    assert any("0 of 1 staff" in v for v in evaluate(p, only([], p))["violations"])


# ------------------------------------------------------------------------- optimizer
def test_optimized_schedule_breaks_no_rules(problem, optimized):
    result = evaluate(problem, optimized["schedule"])
    assert result["valid"], result["violations"]
    assert optimized["status"] == "OPTIMAL"


def test_optimizer_avoids_overtime_and_beats_baseline(problem, optimized):
    opt = evaluate(problem, optimized["schedule"])
    base = evaluate(problem, greedy_schedule(problem))
    assert opt["overtime_hours"] == 0
    assert opt["total_cost"] < base["total_cost"]


def test_every_shift_has_certified_staff(problem, optimized):
    certified = {s.name for s in problem.staff if s.certified}
    assert all(set(names) & certified for names in optimized["schedule"].values())


def test_optimizer_reports_gaps_instead_of_crashing(problem):
    p = copy.deepcopy(problem)
    for s in p.staff:  # nobody can work nights
        s.no_shifts = ["N"]
    result = evaluate(p, solve(p, time_limit=10, workers=4)["schedule"])
    assert any(" N: 0 of 1 staff" in v for v in result["violations"])


def test_respects_24_hour_rest_setting():
    p = tiny_problem(rest_hours=24)
    result = evaluate(p, solve(p, time_limit=10, workers=4)["schedule"])
    assert not any("rest period" in v for v in result["violations"])
