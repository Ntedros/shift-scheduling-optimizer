"""Shared data model: load the config and staff files, build the list of shift slots,
and check any schedule against the rules.

The rule checker is deliberately separate from the optimizer, so every schedule
(optimized or not) is judged by the same independent code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).parent


@dataclass(frozen=True)
class Slot:
    """One shift on one day, in time order (Day, Evening, Night, next Day, ...)."""

    index: int
    day: int
    date: date
    code: str
    hours: int
    needed: int


@dataclass
class Staff:
    name: str
    type: str
    wage: float
    certified: bool
    no_shifts: list[str] = field(default_factory=list)
    dislikes: list[str] = field(default_factory=list)
    days_off: list[str] = field(default_factory=list)
    max_weekly_hours: int | None = None
    min_weekly_hours: int | None = None

    def guaranteed_hours(self, problem: Problem, week: int) -> int:
        """Full-time guaranteed hours for a week, less approved days off (paid as leave, not idle time)."""
        if self.type != "full_time":
            return 0
        rules = problem.config["rules"]
        week_dates = {
            s.date.isoformat() for s in problem.slots if problem.week_of(s) == week
        }
        off = len(week_dates & set(self.days_off))
        return max(0, rules["full_time_guaranteed_hours"] - off * problem.slot_hours)

    def available(self, slot: Slot) -> bool:
        return (
            slot.code not in self.no_shifts
            and slot.date.isoformat() not in self.days_off
        )


@dataclass
class Problem:
    config: dict
    staff: list[Staff]
    slots: list[Slot]

    @property
    def days(self) -> int:
        return self.config["weeks"] * 7

    @property
    def shifts_per_day(self) -> int:
        return len(self.config["shifts"])

    @property
    def slot_hours(self) -> int:
        return self.slots[0].hours

    def week_of(self, slot: Slot) -> int:
        return slot.day // 7


def load_problem(
    config_path: Path = ROOT / "config.json", staff_path: Path = ROOT / "staff.json"
) -> Problem:
    config = json.loads(Path(config_path).read_text())
    return problem_from_data(config, json.loads(Path(staff_path).read_text()))


def problem_from_data(config: dict, staff_records: list[dict]) -> Problem:
    """Build a problem from plain Python data (used by the web app)."""
    staff = [Staff(**s) for s in staff_records]
    names = [s.name for s in staff]
    if len(set(names)) != len(names):
        raise ValueError("Each staff member needs a unique name.")
    return Problem(config, staff, build_slots(config))


def build_slots(config: dict) -> list[Slot]:
    hours = {s["hours"] for s in config["shifts"]}
    if len(hours) != 1 or 24 % hours.pop() != 0:
        raise ValueError(
            "This version expects equal-length shifts that tile the day (for example 3 x 8 hours)."
        )
    start = date.fromisoformat(config["start_date"])
    slots = []
    for day in range(config["weeks"] * 7):
        d = start + timedelta(days=day)
        kind = "weekend" if d.weekday() >= 5 else "weekday"
        for shift in config["shifts"]:
            slots.append(
                Slot(
                    index=len(slots),
                    day=day,
                    date=d,
                    code=shift["code"],
                    hours=shift["hours"],
                    needed=config["staff_needed"][kind][shift["code"]],
                )
            )
    return slots


# --------------------------------------------------------------------------- checking
def rest_window_slots(problem: Problem) -> int:
    """How many empty slots in a row make up the weekly rest period (36 hours -> 5 slots of 8 hours)."""
    hours = problem.config["rules"]["weekly_rest_hours"]
    return -(
        -hours // problem.slot_hours
    )  # round up: 36 h needs 5 empty 8-hour slots (40 h)


def evaluate(problem: Problem, schedule: dict[int, list[str]]) -> dict:
    """Check a schedule against every rule and work out hours, overtime and cost.

    schedule maps slot index -> list of staff names working that slot.
    """
    rules = problem.config["rules"]
    by_name = {s.name: s for s in problem.staff}
    works = {s.name: [False] * len(problem.slots) for s in problem.staff}
    violations: list[str] = []

    for slot in problem.slots:
        names = schedule.get(slot.index, [])
        for n in names:
            works[n][slot.index] = True
            if not by_name[n].available(slot):
                violations.append(
                    f"{n} scheduled when unavailable ({slot.date} {slot.code})"
                )
        if len(names) < slot.needed:
            violations.append(
                f"{slot.date} {slot.code}: {len(names)} of {slot.needed} staff"
            )
        cert = sum(by_name[n].certified for n in names)
        if cert < problem.config["certified_needed_per_shift"]:
            violations.append(f"{slot.date} {slot.code}: no certified staff")

    spd, window = problem.shifts_per_day, rest_window_slots(problem)
    summary = {}
    total_cost = 0.0
    for s in problem.staff:
        w = works[s.name]
        for d in range(problem.days):
            if sum(w[d * spd : (d + 1) * spd]) > 1:
                violations.append(f"{s.name} works more than one shift on day {d + 1}")
        if rules["no_back_to_back_shifts"]:
            for t in range(len(w) - 1):
                if w[t] and w[t + 1]:
                    violations.append(f"{s.name} works back-to-back shifts at slot {t}")
        worked_days = [any(w[d * spd : (d + 1) * spd]) for d in range(problem.days)]
        run = best = 0
        for wd in worked_days:
            run = run + 1 if wd else 0
            best = max(best, run)
        if best > rules["max_consecutive_days"]:
            violations.append(f"{s.name} works {best} days in a row")

        hours_by_week, ot_by_week, idle_by_week, cost = [], [], [], 0.0
        for week in range(problem.config["weeks"]):
            week_slots = range(week * 7 * spd, (week + 1) * 7 * spd)
            # weekly rest: a run of `window` empty slots must start inside the week
            padded = w + [False] * window
            if not any(not any(padded[k : k + window]) for k in week_slots):
                violations.append(
                    f"{s.name} has no {rules['weekly_rest_hours']}-hour rest period in week {week + 1}"
                )
            hours = sum(problem.slots[t].hours for t in week_slots if w[t])
            ot = max(0, hours - rules["standard_weekly_hours"])
            if s.min_weekly_hours is not None and hours < s.min_weekly_hours:
                violations.append(
                    f"{s.name} works {hours} h in week {week + 1}, under their {s.min_weekly_hours} h minimum"
                )
            if s.max_weekly_hours is not None and hours > s.max_weekly_hours:
                violations.append(
                    f"{s.name} works {hours} h in week {week + 1}, over their {s.max_weekly_hours} h limit"
                )
            idle = max(
                0, s.guaranteed_hours(problem, week) - hours
            )  # guaranteed hours paid but not worked
            hours_by_week.append(hours)
            ot_by_week.append(ot)
            idle_by_week.append(idle)
            cost += (
                s.wage * (hours + idle)
                + (rules["overtime_multiplier"] - 1) * s.wage * ot
            )
        disliked = sum(
            w[t] for t in range(len(w)) if problem.slots[t].code in s.dislikes
        )
        quick_returns = sum(w[t] and w[t + 2] for t in range(len(w) - 2))
        summary[s.name] = {
            "type": s.type,
            "hours_by_week": hours_by_week,
            "overtime_hours": sum(ot_by_week),
            "unused_guaranteed_hours": sum(idle_by_week),
            "disliked_shifts": disliked,
            "quick_returns": quick_returns,
            "cost": round(cost, 2),
        }
        total_cost += cost

    return {
        "valid": not violations,
        "violations": violations,
        "total_cost": round(total_cost, 2),
        "overtime_hours": sum(v["overtime_hours"] for v in summary.values()),
        "overtime_cost": round(
            sum(
                (rules["overtime_multiplier"]) * by_name[n].wage * v["overtime_hours"]
                for n, v in summary.items()
            ),
            2,
        ),
        "unused_guaranteed_hours": sum(
            v["unused_guaranteed_hours"] for v in summary.values()
        ),
        "disliked_shifts": sum(v["disliked_shifts"] for v in summary.values()),
        "quick_returns": sum(v["quick_returns"] for v in summary.values()),
        "staff": summary,
    }
