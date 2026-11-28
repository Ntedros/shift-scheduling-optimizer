"""Oversight: turn a schedule into alerts a coordinator should see, and change notices for staff."""

from __future__ import annotations

from datetime import date

from roster import Problem, evaluate, fmt_time, schedule_changes

LEVELS = ("critical", "warning", "info")
ICON = {"critical": "🔴", "warning": "🟠", "info": "🔵"}


def _kind(violation: str) -> str:
    v = violation.lower()
    if "not covered" in v:
        return "Uncovered shift"
    if "certified" in v:
        return "No certified staff"
    if "rest" in v or "overlapping" in v:
        return "Rest rule"
    if "leave" in v or "can't work" in v or "not set up" in v:
        return "Availability"
    if "limit" in v:
        return "Max hours"
    if "in a row" in v:
        return "Days in a row"
    if "more staff" in v:
        return "Over-staffed"
    return "Rule problem"


def build_alerts(problem: Problem, schedule: dict, result: dict | None = None) -> list[dict]:
    """Every alert, most urgent first. Each has level, kind, message and (optional) person."""
    res = result or evaluate(problem, schedule)
    rules = problem.rules
    out: list[dict] = []

    for v in res["violations"]:
        out.append({"level": "critical", "kind": _kind(v), "message": v, "person": None})

    weekly = rules["standard_weekly_hours"]
    weekend_counts = {}
    for name, s in res["staff"].items():
        if s["overtime_hours"] > 0:
            out.append(
                {
                    "level": "warning",
                    "kind": "Overtime",
                    "person": name,
                    "message": f"{name} has {s['overtime_hours']:g}h of overtime",
                }
            )
        for w, h in enumerate(s["hours_by_week"]):
            if s["overtime_hours"] == 0 and h >= weekly and not rules["averaging_agreement"]:
                out.append(
                    {
                        "level": "info",
                        "kind": "At the overtime line",
                        "person": name,
                        "message": f"{name} is at {h:g}h in week {w + 1}. Any extra shift that week is overtime.",
                    }
                )
        if s["requests_broken"]:
            out.append(
                {
                    "level": "warning",
                    "kind": "Day-off request",
                    "person": name,
                    "message": f"{name} is working {s['requests_broken']} day(s) they asked to have off",
                }
            )
        if s["below_min_hours"] > 0:
            out.append(
                {
                    "level": "warning",
                    "kind": "Under minimum hours",
                    "person": name,
                    "message": f"{name} is {s['below_min_hours']:g}h under their contract minimum",
                }
            )
        if s["unused_guaranteed_hours"] > 0:
            out.append(
                {
                    "level": "warning",
                    "kind": "Idle paid hours",
                    "person": name,
                    "message": f"{name} is paid for {s['unused_guaranteed_hours']:g}h they aren't scheduled",
                }
            )
        if s["quick_returns"]:
            out.append(
                {
                    "level": "warning",
                    "kind": "Quick return",
                    "person": name,
                    "message": f"{name} has {s['quick_returns']} quick return(s) between shifts",
                }
            )
        if s["disliked_shifts"]:
            out.append(
                {
                    "level": "info",
                    "kind": "Disliked shift",
                    "person": name,
                    "message": f"{name} has {s['disliked_shifts']} shift(s) they dislike",
                }
            )
        if s["type"] != "casual":
            weekend_counts[name] = s["weekend_shifts"]

    if len(weekend_counts) > 1:
        hi = max(weekend_counts, key=weekend_counts.get)
        lo = min(weekend_counts, key=weekend_counts.get)
        if weekend_counts[hi] - weekend_counts[lo] >= 3:
            out.append(
                {
                    "level": "warning",
                    "kind": "Uneven weekends",
                    "person": hi,
                    "message": f"{hi} works {weekend_counts[hi]} weekend shifts, {lo} works {weekend_counts[lo]}",
                }
            )

    slots = problem.slot_by_id()
    for d, name in sorted(problem.holidays.items()):
        working = sorted({n for sid, ns in schedule.items() if sid in slots and slots[sid].date == d for n in ns})
        if d in problem.dates:
            out.append(
                {
                    "level": "info",
                    "kind": "Stat holiday",
                    "person": None,
                    "message": f"{name} ({d}): {len(working)} people working at 1.5x",
                }
            )

    order = {lvl: i for i, lvl in enumerate(LEVELS)}
    out.sort(key=lambda a: (order[a["level"]], a["kind"], a["message"]))
    return out


def health(alerts: list[dict]) -> tuple[str, str]:
    """A one-line status and its level."""
    crit = sum(1 for a in alerts if a["level"] == "critical")
    warn = sum(1 for a in alerts if a["level"] == "warning")
    if crit:
        return f"{crit} problem(s) need fixing", "critical"
    if warn:
        return f"Ready, with {warn} thing(s) to review", "warning"
    return "All clear", "ok"


def coverage(problem: Problem, schedule: dict) -> float:
    need = sum(s.needed for s in problem.slots)
    have = sum(min(len(schedule.get(s.id, [])), s.needed) for s in problem.slots)
    return have / need if need else 1.0


def staff_notices(problem: Problem, published: dict, current: dict) -> dict[str, str]:
    """A plain-language message for each person whose shifts changed since the schedule was published."""
    slots = problem.slot_by_id()
    by_person: dict[str, dict[str, list[str]]] = {}
    for c in schedule_changes(published, current):
        sid = f"{c['home']}|{c['date']}|{c['shift']}"
        if sid not in slots:
            continue
        s = slots[sid]
        d = date.fromisoformat(s.date)
        text = f"{d:%a %b} {d.day}, {s.name} {fmt_time(s.start)}-{fmt_time(s.end)} at {s.home}"
        by_person.setdefault(c["name"], {"added": [], "removed": []})[c["change"]].append(text)
    notices = {}
    for name, ch in sorted(by_person.items()):
        first = name.split()[0]
        lines = [f"Hi {first},", "", "Your schedule has changed."]
        if ch["added"]:
            lines += ["", "New shifts:"] + [f"- {t}" for t in ch["added"]]
        if ch["removed"]:
            lines += ["", "Shifts you no longer have:"] + [f"- {t}" for t in ch["removed"]]
        lines += ["", "Please reply to confirm. Thank you!"]
        notices[name] = "\n".join(lines)
    return notices
