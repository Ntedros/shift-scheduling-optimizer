"""A coordinator-style schedule to compare against.

It fills shifts in time order, the way many schedules are built by hand:
certified staff first when a shift needs one, then full-time, part-time and casual
staff, with the fewest hours so far first. It checks availability, overlaps,
minimum rest, shifts per day, days in a row and max hours as it goes, but it never
looks ahead, so weekly rest and overtime can slip.
"""

from __future__ import annotations

from roster import QH, Problem, conflicts

RANK = {"full_time": 0, "part_time": 1, "casual": 2}


def greedy_schedule(problem: Problem) -> dict:
    rules = problem.rules
    schedule = {s.id: [] for s in problem.slots}
    worked = {p.name: [] for p in problem.staff}
    hours = {(p.name, wk): 0 for p in problem.staff for wk in range(problem.weeks)}

    def can_take(p, slot) -> bool:
        if not p.available(slot) or p.name in schedule[slot.id]:
            return False
        mine = worked[p.name]
        if any(conflicts(problem, a, slot) for a in mine):
            return False
        if sum(1 for a in mine if a.day == slot.day) >= rules["max_shifts_per_day"]:
            return False
        days = {a.day for a in mine} | {slot.day}
        run, d = 1, slot.day - 1
        while d in days:
            run, d = run + 1, d - 1
        d = slot.day + 1
        while d in days:
            run, d = run + 1, d + 1
        if run > rules["max_consecutive_days"]:
            return False
        cap = p.max_weekly_hours
        return cap is None or hours[p.name, slot.week] + slot.length <= cap * QH

    for slot in problem.slots:
        for _seat in range(slot.needed):
            have_cert = sum(1 for n in schedule[slot.id] if problem.staff_by_name()[n].certified)
            need_cert = have_cert < slot.certified_needed
            options = [p for p in problem.staff if can_take(p, slot)]
            if not options:
                break
            options.sort(
                key=lambda p: (
                    0 if (p.certified or not need_cert) else 1,
                    RANK[p.type],
                    hours[p.name, slot.week],
                    p.wage,
                    p.name,
                )
            )
            pick = options[0]
            schedule[slot.id].append(pick.name)
            worked[pick.name].append(slot)
            hours[pick.name, slot.week] += slot.length
    return schedule
