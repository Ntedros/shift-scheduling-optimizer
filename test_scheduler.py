"""Tests for the scheduling engine. Run with: pytest -q"""

import copy
import io
import json

import openpyxl
import pytest

from actions import (
    grid_to_schedule,
    home_grid,
    load_project,
    move,
    project_json,
    rank_cover,
    sick_call,
    swap,
    to_excel,
)
from baseline import greedy_schedule
from optimizer import solve
from roster import (
    QH,
    ROOT,
    evaluate,
    has_weekly_rest,
    load_problem,
    manitoba_holidays,
    problem_from_data,
)

CONFIG = json.loads((ROOT / "config.json").read_text())
STAFF = json.loads((ROOT / "staff.json").read_text())


def small(weeks=1, **rules):
    config = copy.deepcopy(CONFIG)
    config["weeks"] = weeks
    config["rules"].update(rules)
    return problem_from_data(config, STAFF)


@pytest.fixture(scope="module")
def full():
    p = load_problem()
    return p, solve(p, time_limit=8)


@pytest.fixture(scope="module")
def week():
    p = small()
    return p, solve(p, time_limit=5)


# ------------------------------------------------------------ holidays and setup
def test_manitoba_holidays_2026():
    h = manitoba_holidays(2026)
    assert len(h) == 9
    for d in [
        "2026-01-01",
        "2026-02-16",
        "2026-04-03",
        "2026-05-18",
        "2026-07-01",
        "2026-09-07",
        "2026-09-30",
        "2026-10-12",
        "2026-12-25",
    ]:
        assert d in h


def test_demo_period_finds_christmas_and_new_year():
    p = load_problem()
    assert set(p.holidays) == {"2026-12-25", "2027-01-01"}
    assert any(s.holiday for s in p.slots)


def test_custom_shifts_can_be_12_hours_and_overlap():
    config = copy.deepcopy(CONFIG)
    config["homes"][1]["shifts"] = [
        {"code": "LD", "name": "Long day", "start": "07:00", "hours": 12, "weekday": 1, "weekend": 1},
        {"code": "LN", "name": "Long night", "start": "19:00", "hours": 12, "weekday": 1, "weekend": 1},
        {"code": "M", "name": "Mid", "start": "10:00", "hours": 6, "weekday": 1, "weekend": 0, "certified": 0},
    ]
    p = problem_from_data(config, STAFF)
    ld = next(s for s in p.slots if s.code == "LD")
    ln = next(s for s in p.slots if s.code == "LN")
    assert ld.hours == 12 and ln.night and not ld.night


def test_bad_start_time_is_rejected():
    config = copy.deepcopy(CONFIG)
    config["homes"][0]["shifts"][0]["start"] = "7:10"
    with pytest.raises(ValueError):
        problem_from_data(config, STAFF)


def test_duplicate_names_are_rejected():
    with pytest.raises(ValueError):
        problem_from_data(CONFIG, STAFF + [STAFF[0]])


# ------------------------------------------------------------ rule checker
def test_overlap_and_min_rest_are_caught():
    p = small()
    sched = {s.id: [] for s in p.slots}
    d = next(s for s in p.slots if s.home == "Maple House" and s.code == "D")
    e = next(s for s in p.slots if s.home == "Maple House" and s.code == "E" and s.date == d.date)
    sched[d.id] = ["Ben"]
    sched[e.id] = ["Ben"]
    v = " ".join(evaluate(p, sched)["violations"])
    assert "rest between shifts" in v


def test_weekly_rest_needs_36_hours():
    p = small()
    days = [s for s in p.slots if s.home == "Maple House" and s.code == "D"]
    # Monday to Friday day shifts leave Friday 15:00 to the week's end: 57h of rest
    assert has_weekly_rest(p, days[:5], 0)
    # Monday to Saturday leaves only 33h inside the week
    assert not has_weekly_rest(p, days[:6], 0)
    # under the 24h rule for most workers, 33h is enough
    assert has_weekly_rest(small(weekly_rest_hours=24), days[:6], 0)


def test_daily_overtime_for_12_hour_shifts_and_averaging():
    config = copy.deepcopy(CONFIG)
    config["weeks"] = 1
    config["homes"] = [
        {
            "name": "Solo",
            "certified_needed": 0,
            "shifts": [
                {"code": "LD", "name": "Long day", "start": "07:00", "hours": 12, "weekday": 1, "weekend": 1}
            ],
        }
    ]
    staff = [{"name": "Al", "type": "casual", "wage": 20}]
    p = problem_from_data(config, staff)
    sched = {s.id: (["Al"] if i in (0, 2, 4) else []) for i, s in enumerate(p.slots)}
    res = evaluate(p, sched)
    assert res["overtime_hours"] == 12  # 4h over 8 on each of 3 days
    config["rules"]["averaging_agreement"] = True
    p2 = problem_from_data(config, staff)
    assert evaluate(p2, sched)["overtime_hours"] == 0  # 36h is under 40


def test_holiday_premium_is_half_extra():
    p = load_problem()
    xmas = next(s for s in p.slots if s.holiday)
    sched = {s.id: [] for s in p.slots}
    sched[xmas.id] = ["Lena"]
    lena = evaluate(p, sched)["staff"]["Lena"]
    assert lena["holiday_hours"] == xmas.hours
    assert lena["cost"] == pytest.approx(xmas.hours * 19.25 * 1.5)


# ------------------------------------------------------------ optimizer
def test_optimizer_follows_every_rule(full):
    p, res = full
    out = evaluate(p, res["schedule"])
    assert out["valid"], out["violations"][:5]
    assert out["overtime_hours"] == 0


def test_optimizer_beats_coordinator_schedule(full):
    p, res = full
    opt = evaluate(p, res["schedule"])
    base = evaluate(p, greedy_schedule(p))
    assert opt["total_cost"] < base["total_cost"]
    assert len(base["violations"]) > 0


def test_staff_only_work_their_homes(full):
    p, res = full
    slots = p.slot_by_id()
    people = p.staff_by_name()
    for sid, names in res["schedule"].items():
        for n in names:
            assert people[n].can_work_home(slots[sid].home)


def test_requests_and_dislikes_are_respected_when_possible(full):
    p, res = full
    out = evaluate(p, res["schedule"])
    assert out["requests_broken"] == 0
    assert out["disliked_shifts"] <= 2


def test_locks_are_kept(week):
    p, res = week
    slot = next(s for s in p.slots if s.home == "Maple House" and s.code == "N")
    who = next(n for n in ("Rosa", "Kiran") if n not in res["schedule"][slot.id])
    new = solve(p, time_limit=5, locks={(slot.id, who): 1})
    assert who in new["schedule"][slot.id]
    assert evaluate(p, new["schedule"])["valid"]


def test_impossible_locks_raise(week):
    p, _ = week
    d = next(s for s in p.slots if s.home == "Maple House" and s.code == "D")
    e = next(s for s in p.slots if s.home == "Maple House" and s.code == "E" and s.date == d.date)
    with pytest.raises(RuntimeError):
        solve(p, time_limit=5, locks={(d.id, "Ben"): 1, (e.id, "Ben"): 1})


def test_sick_call_changes_little(week):
    p, res = week
    sched = res["schedule"]
    name = next(n for n in sched[p.slots[0].id])
    day = p.slots[0].date
    out = sick_call(p, sched, name, [day], time_limit=5)
    assert all(name not in out["schedule"][s.id] for s in p.slots if s.date == day)
    assert evaluate(p, out["schedule"])["valid"]
    assert len(out["changes"]) <= 12


# ------------------------------------------------------------ actions and export
def test_rank_cover_puts_rule_breakers_last(week):
    p, res = week
    slot = p.slots[0]
    out_name = res["schedule"][slot.id][0]
    table = rank_cover(p, res["schedule"], slot.id, out_name)
    assert not table.empty
    assert list(table["rule problems"]) == sorted(table["rule problems"])
    assert out_name not in set(table["name"])


def test_move_and_swap():
    sched = {"a": ["X"], "b": ["Y"]}
    assert swap(sched, "a", "X", "b", "Y") == {"a": ["Y"], "b": ["X"]}
    assert move(sched, "a", "X", None) == {"a": [], "b": ["Y"]}
    assert sched == {"a": ["X"], "b": ["Y"]}


def test_grid_round_trip(week):
    p, res = week
    for home in p.homes:
        grid = home_grid(p, res["schedule"], home)
        back = grid_to_schedule(p, res["schedule"], home, grid)
        for s in p.slots:
            if s.home == home:
                assert sorted(back[s.id]) == sorted(res["schedule"][s.id])


def test_excel_export_has_sheets(week):
    p, res = week
    book = openpyxl.load_workbook(io.BytesIO(to_excel(p, res["schedule"])))
    assert {"Overview", "Maple House", "Birch House", "By person", "Hours and cost"} <= set(book.sheetnames)


def test_project_round_trip(week):
    p, res = week
    text = project_json(CONFIG, STAFF, res["schedule"], {("x|y|z", "Ben"): 1})
    back = load_project(text)
    assert back["schedule"] == res["schedule"]
    assert back["locks"] == {("x|y|z", "Ben"): 1}


def test_quarter_hour_units():
    assert QH == 4


# ------------------------------------------------------------ oversight and notices
def test_alerts_flag_problems_and_overtime():
    from alerts import build_alerts, health

    p = small()
    empty = {s.id: [] for s in p.slots}
    alerts = build_alerts(p, empty)
    assert alerts[0]["level"] == "critical"
    assert any(a["kind"] == "Uncovered shift" for a in alerts)
    assert health(alerts)[1] == "critical"


def test_clean_schedule_has_no_critical_alerts(full):
    from alerts import build_alerts, coverage, health

    p, res = full
    alerts = build_alerts(p, res["schedule"])
    assert not [a for a in alerts if a["level"] == "critical"]
    assert health(alerts)[1] in ("ok", "warning")
    assert coverage(p, res["schedule"]) == 1.0
    assert any(a["kind"] == "Stat holiday" for a in alerts)


def test_staff_notices_only_for_people_who_changed(week):
    from alerts import staff_notices

    p, res = week
    slot = p.slots[0]
    out_name = res["schedule"][slot.id][0]
    in_name = next(s.name for s in p.staff if s.name not in res["schedule"][slot.id])
    changed = move(res["schedule"], slot.id, out_name, in_name)
    notices = staff_notices(p, res["schedule"], changed)
    assert set(notices) == {out_name, in_name}
    assert "New shifts" in notices[in_name]
    assert "no longer have" in notices[out_name]
    assert staff_notices(p, res["schedule"], res["schedule"]) == {}
