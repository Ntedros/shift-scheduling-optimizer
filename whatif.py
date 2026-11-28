"""What-if scenarios: change the setup or team, rebuild, and compare with the current schedule."""

from __future__ import annotations

import copy

from optimizer import solve
from roster import evaluate, parse_time, problem_from_data

RULE_KEYS = {
    "averaging_agreement": "Averaging agreement",
    "weekly_rest_hours": "Weekly rest hours",
    "max_consecutive_days": "Max days in a row",
    "min_rest_hours": "Minimum rest between shifts",
}
STAFF_TYPES = {"full_time": "full-time", "part_time": "part-time", "casual": "casual"}


def _home(config: dict, name: str) -> dict:
    for h in config["homes"]:
        if h["name"] == name:
            return h
    raise ValueError(f"There's no home called '{name}'")


def _is_night(shift: dict) -> bool:
    if "night" in shift:
        return bool(shift["night"])
    q = parse_time(shift["start"])
    return q >= 19 * 4 or q < 5 * 4


def apply_scenario(config: dict, staff: list[dict], scenario: dict) -> tuple[dict, list[dict], list[str]]:
    """Return changed copies of the config and team, plus a plain list of what changed."""
    cfg, team = copy.deepcopy(config), copy.deepcopy(staff)
    notes: list[str] = []

    # 1. switch a home to 12-hour shifts
    home12 = scenario.get("twelve_hour_home")
    if home12:
        h = _home(cfg, home12)
        days = [s for s in h["shifts"] if not _is_night(s)]
        nights = [s for s in h["shifts"] if _is_night(s)]
        old_night_codes = {s["code"] for s in nights}

        def most(shifts, key):
            return max((int(s.get(key, 0) or 0) for s in shifts), default=1) or 1

        h["shifts"] = [
            {
                "code": "LD",
                "name": "Long day",
                "start": "07:00",
                "hours": 12,
                "weekday": most(days, "weekday"),
                "weekend": most(days, "weekend"),
                "night": False,
            },
            {
                "code": "LN",
                "name": "Long night",
                "start": "19:00",
                "hours": 12,
                "weekday": most(nights, "weekday"),
                "weekend": most(nights, "weekend"),
                "night": True,
            },
        ]
        for p in team:
            for key in ("no_shifts", "dislikes"):
                codes = p.get(key) or []
                if any(c in old_night_codes for c in codes) and "LN" not in codes:
                    p[key] = list(codes) + ["LN"]
        notes.append(f"{home12} switched to two 12-hour shifts (07:00 and 19:00)")

    # 2. staffing changes
    for d in scenario.get("demand", []):
        h = _home(cfg, d["home"])
        shift = next((s for s in h["shifts"] if s["code"] == d["code"]), None)
        if shift is None:
            raise ValueError(f"{d['home']} has no shift '{d['code']}'")
        for key in ("weekday", "weekend"):
            delta = int(d.get(f"{key}_delta", 0) or 0)
            if delta:
                before = int(shift.get(key, 0) or 0)
                shift[key] = max(0, min(20, before + delta))
                notes.append(f"{d['home']} {shift.get('name', d['code'])} {key}s: {before} → {shift[key]} staff")

    # 3. rules
    for key, value in (scenario.get("rules") or {}).items():
        if key not in RULE_KEYS:
            raise ValueError(f"Unknown rule '{key}'")
        before = cfg.setdefault("rules", {}).get(key)
        if before != value:
            notes.append(f"{RULE_KEYS[key]}: {before} → {value}")
            cfg["rules"][key] = value

    # 4. wages
    pct = float(scenario.get("wage_pct", 0) or 0)
    if pct:
        if not -50 <= pct <= 100:
            raise ValueError("Wage change must be between -50% and +100%")
        for p in team:
            p["wage"] = round(float(p["wage"]) * (1 + pct / 100), 2)
        notes.append(f"All wages {pct:+g}%")

    # 5. new hires
    taken = {p["name"] for p in team}
    for hire in scenario.get("add_staff", []):
        kind = hire.get("type", "full_time")
        if kind not in STAFF_TYPES:
            raise ValueError(f"Unknown staff type '{kind}'")
        count = int(hire.get("count", 1))
        if not 0 <= count <= 10:
            raise ValueError("Add between 1 and 10 people at a time")
        homes = [h for h in hire.get("homes", []) if h]
        for h in homes:
            _home(cfg, h)
        for _ in range(count):
            i = 1
            while f"New {STAFF_TYPES[kind]} {i}" in taken:
                i += 1
            name = f"New {STAFF_TYPES[kind]} {i}"
            taken.add(name)
            rec = {
                "name": name,
                "type": kind,
                "wage": float(hire.get("wage", 21.0)),
                "certified": bool(hire.get("certified", False)),
                "homes": homes,
            }
            if kind == "part_time":
                rec.update(min_weekly_hours=16, max_weekly_hours=24)
            if kind == "casual":
                rec["max_weekly_hours"] = 32
            team.append(rec)
        if count:
            where = ", ".join(homes) if homes else "any home"
            notes.append(f"Hire {count} {STAFF_TYPES[kind]} at ${float(hire.get('wage', 21.0)):.2f}/h ({where})")

    if not notes:
        raise ValueError("This scenario doesn't change anything yet")
    return cfg, team, notes


def metrics(problem, schedule: dict) -> dict:
    res = evaluate(problem, schedule)
    need = sum(s.needed for s in problem.slots)
    have = sum(min(len(schedule.get(s.id, [])), s.needed) for s in problem.slots)
    return {
        "Labour cost": res["total_cost"],
        "Overtime hours": res["overtime_hours"],
        "Stat holiday premium": res["holiday_cost"],
        "Idle paid hours": res["unused_guaranteed_hours"],
        "Coverage": have / need if need else 1.0,
        "Rule problems": len(res["violations"]),
        "Staff": len(problem.staff),
    }


def run_scenario(config: dict, staff: list[dict], scenario: dict, time_limit: float = 10.0) -> dict:
    """Build and score the scenario. Never raises: errors come back in 'error'."""
    out = {"name": scenario.get("name") or "Scenario", "scenario": scenario}
    try:
        cfg, team, notes = apply_scenario(config, staff, scenario)
        out["notes"] = notes
        problem = problem_from_data(cfg, team)
        info = solve(problem, time_limit=time_limit)
    except (ValueError, KeyError, TypeError, RuntimeError) as exc:
        out["error"] = str(exc)
        return out
    out.update(
        config=cfg,
        staff=team,
        schedule=info["schedule"],
        status=info["status"],
        metrics=metrics(problem, info["schedule"]),
    )
    return out


def compare_rows(current: dict, scenarios: list[dict]) -> list[dict]:
    """Rows for a side-by-side table: one row per measure, one column per scenario."""
    keys = list(current)
    rows = []
    for k in keys:
        row = {"": k, "Now": _fmt(k, current[k])}
        for sc in scenarios:
            if "metrics" not in sc:
                row[sc["name"]] = "—"
                continue
            v = sc["metrics"][k]
            delta = v - current[k]
            row[sc["name"]] = _fmt(k, v) + (f" ({_fmt(k, delta, signed=True)})" if abs(delta) > 1e-9 else "")
        rows.append(row)
    return rows


def _fmt(key: str, v: float, signed: bool = False) -> str:
    sign = "+" if signed and v > 0 else ""
    if key in ("Labour cost", "Stat holiday premium"):
        return f"{'-' if v < 0 else sign}${abs(v):,.0f}"
    if key == "Coverage":
        return f"{sign}{v:.0%}" if not signed else f"{sign}{v * 100:.0f} pts"
    return f"{sign}{v:g}"
