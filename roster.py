"""Data model, rule checker and cost model for the 24/7 staff scheduler.

A schedule is a plain dict: slot id -> list of staff names.
A slot id looks like "Maple House|2026-12-21|D".

All rules follow Manitoba's Employment Standards Code defaults:
- 8 hours a day and 40 hours a week before overtime (1.5x), unless an
  averaging agreement is in place
- 36 hours of weekly rest for residential care workers (24 for most others)
- general holidays: hours worked pay an extra 0.5x on top of regular pay
Minimum rest between shifts is not in the Code, so it is an employer policy.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
QH = 4  # time is counted in quarter hours so 7.5 and 12 hour shifts work
STAFF_TYPES = ("full_time", "part_time", "casual")


# ------------------------------------------------------------------ holidays
def easter(year: int) -> date:
    """Western Easter Sunday (anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def manitoba_holidays(year: int) -> dict[str, str]:
    """The nine general holidays in Manitoba's Employment Standards Code."""
    victoria = date(year, 5, 24)
    while victoria.weekday() != 0:
        victoria -= timedelta(days=1)
    days = {
        date(year, 1, 1): "New Year's Day",
        nth_weekday(year, 2, 0, 3): "Louis Riel Day",
        easter(year) - timedelta(days=2): "Good Friday",
        victoria: "Victoria Day",
        date(year, 7, 1): "Canada Day",
        nth_weekday(year, 9, 0, 1): "Labour Day",
        date(year, 9, 30): "National Day for Truth and Reconciliation",
        nth_weekday(year, 10, 0, 2): "Thanksgiving Day",
        date(year, 12, 25): "Christmas Day",
    }
    return {d.isoformat(): name for d, name in sorted(days.items())}


def holidays_in_period(start: date, days: int) -> dict[str, str]:
    end = start + timedelta(days=days - 1)
    found: dict[str, str] = {}
    for year in range(start.year, end.year + 1):
        for d, name in manitoba_holidays(year).items():
            if start.isoformat() <= d <= end.isoformat():
                found[d] = name
    return found


# ------------------------------------------------------------------ model
def parse_time(text: str) -> int:
    """'07:30' -> quarter hours after midnight."""
    hh, mm = str(text).strip().split(":")
    total = int(hh) * 60 + int(mm)
    if not 0 <= total < 24 * 60 or total % 15:
        raise ValueError(f"Start time {text!r} must be between 00:00 and 23:45 in 15 minute steps")
    return total // 15


def fmt_time(qh: int) -> str:
    qh %= 24 * QH
    return f"{qh // QH:02d}:{qh % QH * 15:02d}"


@dataclass(frozen=True)
class Slot:
    id: str
    index: int
    home: str
    day: int  # day number in the period
    date: str
    code: str
    name: str
    start: int  # quarter hours from period start
    end: int
    length: int  # quarter hours
    needed: int
    certified_needed: int
    week: int
    weekend: bool
    night: bool
    holiday: bool

    @property
    def hours(self) -> float:
        return self.length / QH

    @property
    def label(self) -> str:
        return f"{self.name} {fmt_time(self.start)}-{fmt_time(self.end)}"


@dataclass
class Staff:
    name: str
    type: str
    wage: float
    certified: bool = False
    homes: list[str] = field(default_factory=list)  # empty = any home
    no_shifts: list[str] = field(default_factory=list)
    dislikes: list[str] = field(default_factory=list)
    prefers: list[str] = field(default_factory=list)
    days_off: list[str] = field(default_factory=list)  # approved leave, hard
    requests_off: list[str] = field(default_factory=list)  # wishes, soft
    max_weekly_hours: float | None = None
    min_weekly_hours: float | None = None

    def can_work_home(self, home: str) -> bool:
        return not self.homes or home in self.homes

    def can_work_home_any(self, homes: list[str]) -> bool:
        return any(self.can_work_home(h) for h in homes)

    def available(self, slot: Slot) -> bool:
        return self.can_work_home(slot.home) and slot.code not in self.no_shifts and slot.date not in self.days_off

    def guaranteed_qh(self, problem: Problem, week: int) -> int:
        """Paid hours a full-timer is owed this week, less approved days off."""
        if self.type != "full_time":
            return 0
        rules = problem.rules
        week_days = [problem.dates[d] for d in range(week * 7, week * 7 + 7)]
        off = sum(1 for d in week_days if d in self.days_off)
        hours = rules["full_time_guaranteed_hours"] - off * rules["standard_daily_hours"]
        return max(0, round(hours * QH))

    def to_dict(self) -> dict:
        out = {
            "name": self.name,
            "type": self.type,
            "wage": self.wage,
            "certified": self.certified,
            "homes": list(self.homes),
            "no_shifts": list(self.no_shifts),
            "dislikes": list(self.dislikes),
            "prefers": list(self.prefers),
            "days_off": list(self.days_off),
            "requests_off": list(self.requests_off),
        }
        if self.max_weekly_hours is not None:
            out["max_weekly_hours"] = self.max_weekly_hours
        if self.min_weekly_hours is not None:
            out["min_weekly_hours"] = self.min_weekly_hours
        return out


DEFAULT_RULES = {
    "standard_daily_hours": 8,
    "standard_weekly_hours": 40,
    "overtime_multiplier": 1.5,
    "averaging_agreement": False,
    "weekly_rest_hours": 36,
    "min_rest_hours": 8,
    "quick_return_hours": 16,
    "max_shifts_per_day": 1,
    "max_consecutive_days": 6,
    "full_time_guaranteed_hours": 40,
    "holiday_premium": 0.5,
}

DEFAULT_WEIGHTS = {
    "uncovered_shift": 1_000_000,
    "missing_certified_staff": 1_000_000,
    "disliked_shift": 1_500,
    "preferred_shift_bonus": 500,
    "request_off_broken": 4_000,
    "quick_return": 1_000,
    "below_min_hours": 3_000,
    "weekend_fairness": 1_500,
    "night_fairness": 1_500,
    "change_from_previous": 2_500,
}


@dataclass
class Problem:
    config: dict
    staff: list[Staff]
    slots: list[Slot]
    start: date
    dates: list[str]
    weeks: int
    rules: dict
    weights: dict
    holidays: dict[str, str]

    def staff_by_name(self) -> dict[str, Staff]:
        return {s.name: s for s in self.staff}

    def slot_by_id(self) -> dict[str, Slot]:
        return {s.id: s for s in self.slots}

    @property
    def homes(self) -> list[str]:
        return [h["name"] for h in self.config["homes"]]


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.replace(";", ",").split(",") if v.strip()]
    return [str(v).strip() for v in value if str(v).strip()]


def staff_from_records(records: list[dict]) -> list[Staff]:
    staff, seen = [], set()
    for r in records:
        name = str(r.get("name", "")).strip()
        if not name:
            raise ValueError("Every staff member needs a name")
        if name in seen:
            raise ValueError(f"Two staff members are both called {name!r}")
        seen.add(name)
        kind = r.get("type", "full_time")
        if kind not in STAFF_TYPES:
            raise ValueError(f"{name}: type must be one of {', '.join(STAFF_TYPES)}")

        def num(key, r=r):
            v = r.get(key)
            if v is None or (isinstance(v, float) and math.isnan(v)) or v == "":
                return None
            return float(v)

        staff.append(
            Staff(
                name=name,
                type=kind,
                wage=float(r.get("wage", 0)),
                certified=bool(r.get("certified", False)),
                homes=_as_list(r.get("homes")),
                no_shifts=_as_list(r.get("no_shifts")),
                dislikes=_as_list(r.get("dislikes")),
                prefers=_as_list(r.get("prefers")),
                days_off=_as_list(r.get("days_off")),
                requests_off=_as_list(r.get("requests_off")),
                max_weekly_hours=num("max_weekly_hours"),
                min_weekly_hours=num("min_weekly_hours"),
            )
        )
    return staff


def build_slots(config: dict, start: date, days: int, holidays: dict) -> list[Slot]:
    slots: list[Slot] = []
    homes = config.get("homes") or []
    if not homes:
        raise ValueError("Add at least one home")
    names = [h["name"] for h in homes]
    if len(set(names)) != len(names):
        raise ValueError("Each home needs its own name")
    for home in homes:
        if "|" in home["name"]:
            raise ValueError("Home names can't contain '|'")
        codes = [s["code"] for s in home["shifts"]]
        if len(set(codes)) != len(codes):
            raise ValueError(f"{home['name']}: each shift needs its own code")
    for day in range(days):
        d = start + timedelta(days=day)
        iso = d.isoformat()
        weekend = d.weekday() >= 5
        for home in homes:
            for s in home["shifts"]:
                begin = parse_time(s["start"])
                length = round(float(s["hours"]) * QH)
                if not 1 * QH <= length <= 16 * QH:
                    raise ValueError(f"{home['name']} {s['code']}: shifts must be 1 to 16 hours")
                needed = int(s.get("weekend" if weekend else "weekday", 0) or 0)
                if needed <= 0:
                    continue
                abs_start = day * 24 * QH + begin
                night = bool(s.get("night", begin >= 19 * QH or begin < 5 * QH))
                cert = min(needed, int(s.get("certified", home.get("certified_needed", 0)) or 0))
                slots.append(
                    Slot(
                        id=f"{home['name']}|{iso}|{s['code']}",
                        index=len(slots),
                        home=home["name"],
                        day=day,
                        date=iso,
                        code=s["code"],
                        name=s.get("name", s["code"]),
                        start=abs_start,
                        end=abs_start + length,
                        length=length,
                        needed=needed,
                        certified_needed=cert,
                        week=day // 7,
                        weekend=weekend,
                        night=night,
                        holiday=iso in holidays,
                    )
                )
    slots.sort(key=lambda s: (s.start, s.home, s.code))
    return [Slot(**{**s.__dict__, "index": i}) for i, s in enumerate(slots)]


def problem_from_data(config: dict, staff_records: list[dict]) -> Problem:
    start = date.fromisoformat(config["start_date"])
    weeks = int(config.get("weeks", 2))
    if not 1 <= weeks <= 6:
        raise ValueError("Plan between 1 and 6 weeks")
    days = weeks * 7
    rules = {**DEFAULT_RULES, **config.get("rules", {})}
    weights = {**DEFAULT_WEIGHTS, **config.get("weights", {})}
    if "holidays" in config and config["holidays"] is not None:
        holidays = {d: n for d, n in config["holidays"].items()}
    else:
        holidays = holidays_in_period(start, days)
    staff = staff_from_records(staff_records)
    slots = build_slots(config, start, days, holidays)
    dates = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    return Problem(config, staff, slots, start, dates, weeks, rules, weights, holidays)


def load_problem(config_path=ROOT / "config.json", staff_path=ROOT / "staff.json") -> Problem:
    config = json.loads(Path(config_path).read_text())
    staff = json.loads(Path(staff_path).read_text())
    return problem_from_data(config, staff)


# ------------------------------------------------------------------ rule helpers
def conflicts(problem: Problem, a: Slot, b: Slot) -> str | None:
    """Why one person can't work both slots, or None. Assumes a starts first."""
    if a.start > b.start:
        a, b = b, a
    if b.start < a.end:
        return "overlapping shifts"
    gap = b.start - a.end
    if gap < problem.rules["min_rest_hours"] * QH:
        return f"less than {problem.rules['min_rest_hours']:g}h rest between shifts"
    return None


def quick_return(problem: Problem, a: Slot, b: Slot) -> bool:
    if a.start > b.start:
        a, b = b, a
    gap = b.start - a.end
    return 0 <= gap < problem.rules["quick_return_hours"] * QH and conflicts(problem, a, b) is None


def week_bounds(week: int) -> tuple[int, int]:
    return week * 7 * 24 * QH, (week + 1) * 7 * 24 * QH


def has_weekly_rest(problem: Problem, worked: list[Slot], week: int) -> bool:
    """True if there's a block of weekly_rest_hours with no work inside the week."""
    lo, hi = week_bounds(week)
    need = round(problem.rules["weekly_rest_hours"] * QH)
    busy = sorted((max(s.start, lo), min(s.end, hi)) for s in worked if s.end > lo and s.start < hi)
    cursor = lo
    for b_start, b_end in busy:
        if b_start - cursor >= need:
            return True
        cursor = max(cursor, b_end)
    return hi - cursor >= need


def rest_candidates(problem: Problem, week: int, slots: list[Slot]) -> list[int]:
    """Possible starts for the weekly rest block: the week start or any shift end."""
    lo, hi = week_bounds(week)
    need = round(problem.rules["weekly_rest_hours"] * QH)
    starts = {lo} | {s.end for s in slots if lo <= s.end <= hi - need}
    return sorted(a for a in starts if a + need <= hi)


def overtime_qh(problem: Problem, worked: list[Slot]) -> tuple[list[int], int]:
    """Overtime per week and the daily part of it, in quarter hours."""
    rules = problem.rules
    weekly_limit = round(rules["standard_weekly_hours"] * QH)
    daily_limit = round(rules["standard_daily_hours"] * QH)
    if rules["averaging_agreement"]:
        total = sum(s.length for s in worked)
        ot = max(0, total - weekly_limit * problem.weeks)
        return [ot] + [0] * (problem.weeks - 1), 0
    per_week = []
    daily_total = 0
    for w in range(problem.weeks):
        mine = [s for s in worked if s.week == w]
        hours = sum(s.length for s in mine)
        daily = sum(max(0, s.length - daily_limit) for s in mine)
        daily_total += daily
        per_week.append(daily + max(0, hours - daily - weekly_limit))
    return per_week, daily_total


# ------------------------------------------------------------------ evaluation
def assignments_by_person(problem: Problem, schedule: dict) -> dict[str, list[Slot]]:
    slots = problem.slot_by_id()
    out: dict[str, list[Slot]] = {s.name: [] for s in problem.staff}
    for sid, names in schedule.items():
        if sid not in slots:
            continue
        for n in names:
            if n in out:
                out[n].append(slots[sid])
    for v in out.values():
        v.sort(key=lambda s: s.start)
    return out


def evaluate(problem: Problem, schedule: dict) -> dict:
    """Check every rule and price the schedule. Works for any schedule, even a broken one."""
    rules = problem.rules
    staff = problem.staff_by_name()
    slots = problem.slot_by_id()
    violations: list[str] = []

    unknown = sorted({n for names in schedule.values() for n in names if n not in staff})
    for n in unknown:
        violations.append(f"{n} is not on the team list")

    for slot in problem.slots:
        names = [n for n in schedule.get(slot.id, []) if n in staff]
        if len(set(names)) != len(names):
            violations.append(f"{slot.home} {slot.date} {slot.name}: same person listed twice")
        if len(names) < slot.needed:
            violations.append(
                f"{slot.home} {slot.date} {slot.name}: {slot.needed - len(names)} shift(s) not covered"
            )
        if len(names) > slot.needed:
            violations.append(
                f"{slot.home} {slot.date} {slot.name}: {len(names) - slot.needed} more staff than needed"
            )
        certs = sum(1 for n in names if staff[n].certified)
        if certs < slot.certified_needed:
            violations.append(f"{slot.home} {slot.date} {slot.name}: no certified staff on shift")

    by_person = assignments_by_person(problem, schedule)
    people = {}
    total_cost = 0.0
    totals = {
        "regular_pay": 0.0,
        "overtime_hours": 0.0,
        "overtime_cost": 0.0,
        "holiday_hours": 0.0,
        "holiday_cost": 0.0,
        "unused_guaranteed_hours": 0.0,
        "unused_guaranteed_cost": 0.0,
        "disliked_shifts": 0,
        "quick_returns": 0,
        "requests_broken": 0,
        "preferred_shifts": 0,
    }
    cost_by_home = {h: 0.0 for h in problem.homes}
    cost_by_week = [0.0] * problem.weeks
    mult = rules["overtime_multiplier"]

    for name, person in staff.items():
        worked = by_person[name]
        for s in worked:
            if not person.available(s):
                reason = (
                    "not set up for this home"
                    if not person.can_work_home(s.home)
                    else "on approved leave"
                    if s.date in person.days_off
                    else f"can't work {s.code} shifts"
                )
                violations.append(f"{name} on {s.home} {s.date} {s.name}: {reason}")
        for i, a in enumerate(worked):
            for b in worked[i + 1 :]:
                if b.start >= a.end + rules["min_rest_hours"] * QH:
                    break
                why = conflicts(problem, a, b)
                if why:
                    violations.append(f"{name}: {why} ({a.date} {a.name} and {b.date} {b.name})")
        per_day: dict[int, int] = {}
        for s in worked:
            per_day[s.day] = per_day.get(s.day, 0) + 1
        for day, count in per_day.items():
            if count > rules["max_shifts_per_day"]:
                violations.append(f"{name}: {count} shifts on {problem.dates[day]}")
        run = 0
        for day in range(len(problem.dates)):
            run = run + 1 if day in per_day else 0
            if run == rules["max_consecutive_days"] + 1:
                violations.append(
                    f"{name}: more than {rules['max_consecutive_days']} days in a row (to {problem.dates[day]})"
                )
        hours_by_week = []
        for w in range(problem.weeks):
            mine = [s for s in worked if s.week == w]
            if not has_weekly_rest(problem, worked, w):
                violations.append(f"{name}: no {rules['weekly_rest_hours']:g}h weekly rest in week {w + 1}")
            qh = sum(s.length for s in mine)
            hours_by_week.append(qh / QH)
            if person.max_weekly_hours is not None and qh > person.max_weekly_hours * QH:
                violations.append(
                    f"{name}: {qh / QH:g}h in week {w + 1}, over their {person.max_weekly_hours:g}h limit"
                )
        ot_weeks, _ = overtime_qh(problem, worked)
        ot_hours = sum(ot_weeks) / QH
        hol_hours = sum(s.length for s in worked if s.holiday) / QH
        regular = sum(s.length for s in worked) / QH * person.wage
        ot_cost = ot_hours * person.wage * (mult - 1)
        hol_cost = hol_hours * person.wage * rules["holiday_premium"]
        unused = 0.0
        below_min = 0.0
        for w in range(problem.weeks):
            g = person.guaranteed_qh(problem, w) / QH
            unused += max(0.0, g - hours_by_week[w])
            if person.min_weekly_hours is not None:
                below_min += max(0.0, person.min_weekly_hours - hours_by_week[w])
        unused_cost = unused * person.wage
        cost = regular + ot_cost + hol_cost + unused_cost
        total_cost += cost

        for s in worked:
            share = s.length / QH * person.wage * (1 + (rules["holiday_premium"] if s.holiday else 0))
            cost_by_home[s.home] = cost_by_home.get(s.home, 0) + share
            cost_by_week[s.week] += share
        for w, q in enumerate(ot_weeks):
            cost_by_week[w] += q / QH * person.wage * (mult - 1)
        if worked:
            home_hours = {}
            for s in worked:
                home_hours[s.home] = home_hours.get(s.home, 0) + s.length
            main_home = max(home_hours, key=home_hours.get)
            cost_by_home[main_home] += ot_cost + unused_cost
        elif person.homes:
            cost_by_home[person.homes[0]] = cost_by_home.get(person.homes[0], 0) + unused_cost
        elif problem.homes:
            cost_by_home[problem.homes[0]] += unused_cost
        for w in range(problem.weeks):
            g = person.guaranteed_qh(problem, w) / QH
            cost_by_week[w] += max(0.0, g - hours_by_week[w]) * person.wage

        disliked = sum(1 for s in worked if s.code in person.dislikes)
        preferred = sum(1 for s in worked if s.code in person.prefers)
        broken = sum(1 for s in worked if s.date in person.requests_off)
        quick = sum(1 for a, b in zip(worked, worked[1:]) if quick_return(problem, a, b))
        people[name] = {
            "type": person.type,
            "home": ", ".join(person.homes) if person.homes else "any",
            "shifts": len(worked),
            "hours": sum(hours_by_week),
            "hours_by_week": hours_by_week,
            "overtime_hours": ot_hours,
            "holiday_hours": hol_hours,
            "unused_guaranteed_hours": unused,
            "below_min_hours": below_min,
            "weekend_shifts": sum(1 for s in worked if s.weekend),
            "night_shifts": sum(1 for s in worked if s.night),
            "disliked_shifts": disliked,
            "preferred_shifts": preferred,
            "requests_broken": broken,
            "quick_returns": quick,
            "cost": cost,
        }
        totals["regular_pay"] += regular
        totals["overtime_hours"] += ot_hours
        totals["overtime_cost"] += ot_cost
        totals["holiday_hours"] += hol_hours
        totals["holiday_cost"] += hol_cost
        totals["unused_guaranteed_hours"] += unused
        totals["unused_guaranteed_cost"] += unused_cost
        totals["disliked_shifts"] += disliked
        totals["quick_returns"] += quick
        totals["requests_broken"] += broken
        totals["preferred_shifts"] += preferred

    stray = [sid for sid in schedule if sid not in slots and schedule[sid]]
    for sid in stray:
        violations.append(f"{sid}: this shift is no longer in the setup")

    return {
        "valid": not violations,
        "violations": violations,
        "total_cost": total_cost,
        **totals,
        "cost_by_home": cost_by_home,
        "cost_by_week": cost_by_week,
        "staff": people,
    }


def schedule_changes(old: dict, new: dict) -> list[dict]:
    """Who was added to or removed from each shift."""
    changes = []
    for sid in sorted(set(old) | set(new)):
        before, after = set(old.get(sid, [])), set(new.get(sid, []))
        home, day, code = sid.split("|")
        for n in sorted(before - after):
            changes.append({"home": home, "date": day, "shift": code, "change": "removed", "name": n})
        for n in sorted(after - before):
            changes.append({"home": home, "date": day, "shift": code, "change": "added", "name": n})
    return changes


def clean_schedule(problem: Problem, schedule: dict) -> dict:
    """Drop shifts that no longer exist and people no longer on the team."""
    slots = problem.slot_by_id()
    names = problem.staff_by_name()
    return {sid: [n for n in ns if n in names] for sid, ns in schedule.items() if sid in slots}


def now_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")
