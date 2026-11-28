"""Build the cheapest schedule that follows every rule, using Google OR-Tools CP-SAT.

Hard rules (never broken): staff availability, no overlapping shifts, minimum rest
between shifts, shifts per day, days in a row, weekly rest, max weekly hours,
and anything you lock by hand.

Costs the solver keeps as low as it can, in cents: regular pay, overtime premium,
stat holiday premium, paid but unused full-time hours, plus penalties for gaps in
coverage, disliked shifts, broken day-off requests, quick returns, uneven weekend
and night loads, and (for sick calls) changes to the schedule people already have.
"""

from __future__ import annotations

from ortools.sat.python import cp_model

from roster import QH, Problem, conflicts, quick_return, rest_candidates


def _key(slot_id: str, name: str) -> str:
    return f"{slot_id}||{name}"


def lock_dict(locks) -> dict[tuple[str, str], int]:
    """Accept locks as a dict {(slot, name): 0/1}, {'slot||name': 0/1} or a list of triples."""
    if not locks:
        return {}
    out = {}
    items = locks.items() if isinstance(locks, dict) else [((a, b), v) for a, b, v in locks]
    for k, v in items:
        if isinstance(k, str):
            k = tuple(k.split("||", 1))
        out[(k[0], k[1])] = int(v)
    return out


def solve(
    problem: Problem,
    time_limit: float = 30.0,
    workers: int = 8,
    seed: int = 0,
    locks=None,
    previous: dict | None = None,
) -> dict:
    rules, w = problem.rules, problem.weights
    locks = lock_dict(locks)
    m = cp_model.CpModel()
    staff = problem.staff
    slots = problem.slots
    cents = {p.name: p.wage * 100 / QH for p in staff}  # cost of one quarter hour

    x: dict[tuple[str, int], cp_model.IntVar] = {}
    for p in staff:
        for s in slots:
            lock = locks.get((s.id, p.name))
            if lock == 0:
                continue
            if lock == 1 or p.available(s):
                v = m.new_bool_var(f"x_{p.name}_{s.index}")
                x[p.name, s.index] = v
                if lock == 1:
                    m.add(v == 1)

    objective = []

    # coverage
    for s in slots:
        here = [x[p.name, s.index] for p in staff if (p.name, s.index) in x]
        locked_in = sum(1 for p in staff if locks.get((s.id, p.name)) == 1)
        m.add(sum(here) <= max(s.needed, locked_in))
        short = m.new_int_var(0, s.needed, f"short_{s.index}")
        m.add(short >= s.needed - sum(here))
        objective.append(w["uncovered_shift"] * short)
        if s.certified_needed:
            certs = [x[p.name, s.index] for p in staff if p.certified and (p.name, s.index) in x]
            cshort = m.new_int_var(0, s.certified_needed, f"cshort_{s.index}")
            m.add(cshort >= s.certified_needed - sum(certs))
            objective.append(w["missing_certified_staff"] * cshort)

    weekly_limit = round(rules["standard_weekly_hours"] * QH)
    daily_limit = round(rules["standard_daily_hours"] * QH)
    rest_need = round(rules["weekly_rest_hours"] * QH)
    max_run = int(rules["max_consecutive_days"])
    ndays = len(problem.dates)
    fair = [p for p in staff if p.type != "casual"]
    weekend_counts, night_counts = [], []

    for p in staff:
        mine = [s for s in slots if (p.name, s.index) in x]
        if not mine:
            # still owed guaranteed hours even with nothing to work
            for wk in range(problem.weeks):
                objective.append(round(cents[p.name] * p.guaranteed_qh(problem, wk)))
            continue
        xs = {s.index: x[p.name, s.index] for s in mine}

        # no overlap and minimum rest; soft quick returns
        for i, a in enumerate(mine):
            for b in mine[i + 1 :]:
                if b.start >= a.end + rules["quick_return_hours"] * QH:
                    break
                if conflicts(problem, a, b):
                    m.add(xs[a.index] + xs[b.index] <= 1)
                elif quick_return(problem, a, b):
                    q = m.new_bool_var("")
                    m.add(q >= xs[a.index] + xs[b.index] - 1)
                    objective.append(w["quick_return"] * q)

        # shifts per day and days in a row
        work_day = []
        for d in range(ndays):
            today = [xs[s.index] for s in mine if s.day == d]
            if not today:
                work_day.append(0)
                continue
            m.add(sum(today) <= int(rules["max_shifts_per_day"]))
            wd = m.new_bool_var("")
            for v in today:
                m.add(wd >= v)
            m.add(wd <= sum(today))
            work_day.append(wd)
        for d in range(ndays - max_run):
            window = [v for v in work_day[d : d + max_run + 1] if not isinstance(v, int)]
            if len(window) > max_run:
                m.add(sum(window) <= max_run)

        # weekly rest: pick one rest block per week
        for wk in range(problem.weeks):
            choices = []
            for a in rest_candidates(problem, wk, mine):
                blocking = [xs[s.index] for s in mine if s.start < a + rest_need and s.end > a]
                if not blocking:
                    choices = []
                    break
                r = m.new_bool_var("")
                for v in blocking:
                    m.add(v <= 1 - r)
                choices.append(r)
            else:
                m.add_bool_or(choices)

        # hours and overtime
        hours, daily = [], []
        for wk in range(problem.weeks):
            week_slots = [s for s in mine if s.week == wk]
            h = sum(s.length * xs[s.index] for s in week_slots)
            hours.append(h)
            daily.append(sum(max(0, s.length - daily_limit) * xs[s.index] for s in week_slots))
            if p.max_weekly_hours is not None:
                m.add(h <= round(p.max_weekly_hours * QH))
            if p.min_weekly_hours is not None:
                below = m.new_int_var(0, 200 * QH, "")
                m.add(below >= round(p.min_weekly_hours * QH) - h)
                objective.append(round(w["below_min_hours"] / QH) * below)
            g = p.guaranteed_qh(problem, wk)
            if g:
                under = m.new_int_var(0, g, "")
                m.add(under >= g - h)
                objective.append(round(cents[p.name]) * under)
        ot_rate = round(cents[p.name] * (rules["overtime_multiplier"] - 1))
        if rules["averaging_agreement"]:
            ot = m.new_int_var(0, 200 * QH * problem.weeks, "")
            m.add(ot >= sum(hours) - weekly_limit * problem.weeks)
            objective.append(ot_rate * ot)
        else:
            for wk in range(problem.weeks):
                ot = m.new_int_var(0, 200 * QH, "")
                m.add(ot >= hours[wk] - daily[wk] - weekly_limit)
                objective.append(ot_rate * (ot + daily[wk]))

        # pay, holiday premium and preferences
        for s in mine:
            v = xs[s.index]
            pay = cents[p.name] * s.length * (1 + (rules["holiday_premium"] if s.holiday else 0))
            cost = round(pay)
            if s.code in p.dislikes:
                cost += w["disliked_shift"]
            if s.code in p.prefers:
                cost -= w["preferred_shift_bonus"]
            if s.date in p.requests_off:
                cost += w["request_off_broken"]
            if previous is not None:
                had = p.name in previous.get(s.id, [])
                if had:
                    objective.append(w["change_from_previous"] * (1 - v))
                else:
                    cost += w["change_from_previous"]
            objective.append(cost * v)

        if p in fair:
            weekend_counts.append(sum(xs[s.index] for s in mine if s.weekend))
            night_counts.append(sum(xs[s.index] for s in mine if s.night))

    # fairness: keep the busiest person's weekend and night load low
    for counts, weight in ((weekend_counts, w["weekend_fairness"]), (night_counts, w["night_fairness"])):
        if counts and weight:
            top = m.new_int_var(0, len(slots), "")
            for c in counts:
                m.add(top >= c)
            objective.append(weight * top)

    m.minimize(sum(objective))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(time_limit)
    solver.parameters.num_workers = workers
    solver.parameters.random_seed = seed
    status = solver.solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        if status == cp_model.INFEASIBLE:
            raise RuntimeError(
                "No schedule can follow every hard rule with these settings. "
                "Check locked shifts, approved leave and max hours."
            )
        raise RuntimeError("The solver ran out of time before finding a schedule. Try a longer time limit.")

    schedule = {s.id: [] for s in slots}
    for (name, idx), v in x.items():
        if solver.value(v):
            schedule[slots[idx].id].append(name)
    return {
        "schedule": schedule,
        "status": solver.status_name(status),
        "objective": solver.objective_value,
        "best_bound": solver.best_objective_bound,
        "seconds": solver.wall_time,
    }
