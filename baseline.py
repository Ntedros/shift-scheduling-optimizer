"""A simple "by hand" scheduler to compare against.

It goes through the shifts in time order. For each one it picks, in this order:
full-time staff first, then part-time, then casual; within each group, whoever
has the fewest hours so far this week. It skips anyone who would break an
obvious rule right now. It never looks ahead, so it can't see overtime or
weekly rest problems coming. That is roughly how a careful coordinator fills a
schedule from a spreadsheet.
"""

from __future__ import annotations

from roster import Problem


def greedy_schedule(problem: Problem) -> dict[int, list[str]]:
    rules, spd = problem.config["rules"], problem.shifts_per_day
    works = {s.name: set() for s in problem.staff}
    schedule: dict[int, list[str]] = {}

    def week_hours(name: str, week: int) -> int:
        return sum(
            problem.slots[t].hours
            for t in works[name]
            if problem.week_of(problem.slots[t]) == week
        )

    def days_in_a_row_if_added(name: str, day: int) -> int:
        run, d = 1, day - 1
        while d >= 0 and any(d * spd + k in works[name] for k in range(spd)):
            run, d = run + 1, d - 1
        return run

    for slot in problem.slots:
        chosen: list[str] = []
        for need_certified in (True, False):  # place one certified person first
            candidates = []
            for s in problem.staff:
                if s.name in chosen or not s.available(slot):
                    continue
                if need_certified and not s.certified:
                    continue
                if any(slot.day * spd + k in works[s.name] for k in range(spd)):
                    continue  # already working today
                if (
                    rules["no_back_to_back_shifts"]
                    and (slot.index - 1) in works[s.name]
                ):
                    continue
                if (
                    days_in_a_row_if_added(s.name, slot.day)
                    > rules["max_consecutive_days"]
                ):
                    continue
                week = problem.week_of(slot)
                if (
                    s.max_weekly_hours is not None
                    and week_hours(s.name, week) + slot.hours > s.max_weekly_hours
                ):
                    continue
                candidates.append(s)
            rank = {"full_time": 0, "part_time": 1, "casual": 2}
            candidates.sort(
                key=lambda s: (
                    rank[s.type],
                    week_hours(s.name, problem.week_of(slot)),
                    s.wage,
                )
            )
            take = 1 if need_certified else slot.needed - len(chosen)
            for s in candidates[: max(take, 0)]:
                chosen.append(s.name)
                works[s.name].add(slot.index)
        schedule[slot.index] = chosen
    return schedule
