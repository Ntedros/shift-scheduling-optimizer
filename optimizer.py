"""Build the best 24/7 schedule with Google OR-Tools (CP-SAT constraint solver).

Decision: x[person, slot] = 1 if that person works that shift.

Hard rules (the solver must obey these)
    - availability and days off
    - at most one shift per person per day
    - no back-to-back shifts (employer policy setting)
    - at most N days in a row
    - a weekly rest period of at least 36 consecutive hours
      (Manitoba: 24 hours for most employees, 36 for residential care workers)
    - weekly hour limits, including part-time minimums

Soft goals (the solver balances these in one cost, in cents)
    - fill every shift, with at least one certified staff member  (very high penalty if missed)
    - pay: regular hours + overtime at 1.5x after 40 hours a week
    - full-time staff are paid for their guaranteed 40 hours even if scheduled less
      (minus approved days off), so unused guaranteed hours count as a real cost
    - avoid shifts people dislike
    - avoid quick returns (only 8 hours off between shifts, like a night then an evening)
"""

from __future__ import annotations

from ortools.sat.python import cp_model

from roster import Problem, rest_window_slots


def solve(
    problem: Problem, time_limit: float = 30.0, workers: int = 8, seed: int = 0
) -> dict:
    cfg, rules, pen = (
        problem.config,
        problem.config["rules"],
        problem.config["penalties"],
    )
    staff, slots = problem.staff, problem.slots
    spd, weeks, window = (
        problem.shifts_per_day,
        cfg["weeks"],
        rest_window_slots(problem),
    )
    std = rules["standard_weekly_hours"]
    m = cp_model.CpModel()

    x = {
        (e, t): m.new_bool_var(f"x_{e}_{t}")
        for e in range(len(staff))
        for t in range(len(slots))
    }

    # availability
    for e, s in enumerate(staff):
        for slot in slots:
            if not s.available(slot):
                m.add(x[e, slot.index] == 0)

    # coverage, with slack variables so the model always solves and reports any gap
    short, cert_short = {}, {}
    for slot in slots:
        t = slot.index
        short[t] = m.new_int_var(0, slot.needed, f"short_{t}")
        m.add(sum(x[e, t] for e in range(len(staff))) + short[t] == slot.needed)
        cert_short[t] = m.new_bool_var(f"cert_short_{t}")
        m.add(
            sum(x[e, t] for e, s in enumerate(staff) if s.certified) + cert_short[t]
            >= cfg["certified_needed_per_shift"]
        )

    work_day = {}
    for e, s in enumerate(staff):
        for d in range(problem.days):
            day_slots = [x[e, d * spd + k] for k in range(spd)]
            m.add(sum(day_slots) <= 1)  # one shift per day
            work_day[e, d] = m.new_bool_var(f"wd_{e}_{d}")
            m.add(work_day[e, d] == sum(day_slots))
        if rules["no_back_to_back_shifts"]:
            for t in range(len(slots) - 1):
                m.add(x[e, t] + x[e, t + 1] <= 1)
        n = rules["max_consecutive_days"]
        for d in range(problem.days - n):
            m.add(sum(work_day[e, d + k] for k in range(n + 1)) <= n)

    # weekly rest: in each week, some run of `window` empty slots must start inside that week
    for e in range(len(staff)):
        for w in range(weeks):
            starts = []
            for k in range(w * 7 * spd, (w + 1) * 7 * spd):
                r = m.new_bool_var(f"rest_{e}_{w}_{k}")
                for j in range(k, min(k + window, len(slots))):
                    m.add(x[e, j] == 0).only_enforce_if(r)
                starts.append(r)
            m.add_bool_or(starts)

    # hours, overtime and cost per person per week
    cost_terms, hours_var, ot_var, under_var = [], {}, {}, {}
    for e, s in enumerate(staff):
        wage_cents = round(s.wage * 100)
        extra_ot_cents = round((rules["overtime_multiplier"] - 1) * wage_cents)
        for w in range(weeks):
            week_slots = range(w * 7 * spd, (w + 1) * 7 * spd)
            h = m.new_int_var(0, 7 * 24, f"h_{e}_{w}")
            m.add(h == sum(slots[t].hours * x[e, t] for t in week_slots))
            if s.max_weekly_hours is not None:
                m.add(h <= s.max_weekly_hours)
            if s.min_weekly_hours is not None:
                m.add(h >= s.min_weekly_hours)
            ot = m.new_int_var(0, 7 * 24, f"ot_{e}_{w}")
            m.add(
                ot >= h - std
            )  # overtime = hours above 40 (cost pressure keeps it tight)
            hours_var[e, w], ot_var[e, w] = h, ot
            cost_terms += [wage_cents * h, extra_ot_cents * ot]
            if s.type == "full_time":
                guaranteed = s.guaranteed_hours(problem, w)
                under = m.new_int_var(0, max(guaranteed, 0), f"under_{e}_{w}")
                m.add(under >= guaranteed - h)  # paid but not worked
                under_var[e, w] = under
                cost_terms.append(wage_cents * under)
        for t, slot in enumerate(slots):
            if slot.code in s.dislikes:
                cost_terms.append(pen["disliked_shift"] * x[e, t])
        for t in range(
            len(slots) - 2
        ):  # worked t and t+2 with one empty slot between = 8 hours rest
            quick = m.new_bool_var(f"quick_{e}_{t}")
            m.add_bool_or([x[e, t].Not(), x[e, t + 2].Not(), quick])
            cost_terms.append(pen["quick_return"] * quick)

    cost_terms += [pen["uncovered_shift"] * v for v in short.values()]
    cost_terms += [pen["missing_certified_staff"] * v for v in cert_short.values()]
    m.minimize(sum(cost_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_workers = workers
    solver.parameters.random_seed = seed
    status = solver.solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError(f"No schedule found: {solver.status_name(status)}")

    schedule = {
        t: [staff[e].name for e in range(len(staff)) if solver.value(x[e, t])]
        for t in range(len(slots))
    }
    return {
        "schedule": schedule,
        "status": solver.status_name(status),
        "objective": solver.objective_value,
        "best_bound": solver.best_objective_bound,
        "seconds": round(solver.wall_time, 1),
    }
