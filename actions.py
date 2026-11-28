"""Day-to-day tools on top of the optimizer: tables, cover suggestions, sick calls, swaps, exports."""

from __future__ import annotations

import copy
import html
import io
import json
from datetime import date

import pandas as pd

from optimizer import solve
from roster import Problem, evaluate, fmt_time, schedule_changes

EMPTY = "—"


def day_label(iso: str, holidays: dict | None = None) -> str:
    d = date.fromisoformat(iso)
    star = " ★" if holidays and iso in holidays else ""
    return f"{d:%a} {d.month}/{d.day}{star}"


# ------------------------------------------------------------------ grids
def home_rows(problem: Problem, home: str) -> list[tuple[str, int, str]]:
    """Grid rows for a home: (shift code, seat number, row label)."""
    conf = next(h for h in problem.config["homes"] if h["name"] == home)
    rows = []
    for s in conf["shifts"]:
        seats = max(int(s.get("weekday", 0) or 0), int(s.get("weekend", 0) or 0))
        for i in range(seats):
            label = f"{s.get('name', s['code'])} {s['start']}"
            rows.append((s["code"], i, label if seats == 1 else f"{label} #{i + 1}"))
    return rows


def home_grid(problem: Problem, schedule: dict, home: str) -> pd.DataFrame:
    """Shifts down the side, dates across the top, a name in each cell."""
    slots = problem.slot_by_id()
    data = {}
    for iso in problem.dates:
        col = []
        for code, seat, _ in home_rows(problem, home):
            sid = f"{home}|{iso}|{code}"
            if sid not in slots or seat >= slots[sid].needed:
                col.append("")  # not staffed that day
            else:
                names = schedule.get(sid, [])
                col.append(names[seat] if seat < len(names) else EMPTY)
        data[day_label(iso, problem.holidays)] = col
    return pd.DataFrame(data, index=[r[2] for r in home_rows(problem, home)])


def grid_to_schedule(problem: Problem, schedule: dict, home: str, grid: pd.DataFrame) -> dict:
    new = copy.deepcopy(schedule)
    rows = home_rows(problem, home)
    slots = problem.slot_by_id()
    for iso, col in zip(problem.dates, grid.columns):
        for code in {r[0] for r in rows}:
            sid = f"{home}|{iso}|{code}"
            if sid not in slots:
                continue
            names = []
            for i, (c, seat, _) in enumerate(rows):
                if c != code or seat >= slots[sid].needed:
                    continue
                v = grid.iloc[i][col]
                if isinstance(v, str) and v and v != EMPTY:
                    names.append(v)
            new[sid] = names
    return new


def person_grid(problem: Problem, schedule: dict) -> pd.DataFrame:
    """People down the side, dates across the top, the shift they work in each cell."""
    slots = problem.slot_by_id()
    many = len(problem.homes) > 1
    table = {p.name: {day_label(d, problem.holidays): "" for d in problem.dates} for p in problem.staff}
    for sid, names in schedule.items():
        if sid not in slots:
            continue
        s = slots[sid]
        text = (f"{s.home.split()[0]} " if many else "") + f"{s.code} {fmt_time(s.start)}"
        for n in names:
            if n in table:
                col = day_label(s.date, problem.holidays)
                table[n][col] = (table[n][col] + " + " if table[n][col] else "") + text
    for p in problem.staff:
        for d in p.days_off:
            if d in problem.dates:
                col = day_label(d, problem.holidays)
                table[p.name][col] = table[p.name][col] or "leave"
    return pd.DataFrame(table).T


def changed_cells(old: dict, new: dict) -> list[tuple[str, str]]:
    """(slot id, name) pairs that were added by hand."""
    added = [c for c in schedule_changes(old, new) if c["change"] == "added"]
    return [(f"{c['home']}|{c['date']}|{c['shift']}", c["name"]) for c in added]


# ------------------------------------------------------------------ moves
def move(schedule: dict, slot_id: str, out_name: str | None, in_name: str | None) -> dict:
    new = copy.deepcopy(schedule)
    names = new.setdefault(slot_id, [])
    if out_name in names:
        i = names.index(out_name)
        if in_name:
            names[i] = in_name
        else:
            names.pop(i)
    elif in_name and in_name not in names:
        names.append(in_name)
    return new


def swap(schedule: dict, slot_a: str, name_a: str, slot_b: str, name_b: str) -> dict:
    """Two people trade shifts."""
    new = move(schedule, slot_a, name_a, name_b)
    return move(new, slot_b, name_b, name_a)


def rank_cover(problem: Problem, schedule: dict, slot_id: str, out_name: str | None = None) -> pd.DataFrame:
    """Who could take this shift, best first, with what it does to cost and rules."""
    base_sched = move(schedule, slot_id, out_name, None) if out_name else schedule
    base = evaluate(problem, base_sched)
    base_v = set(base["violations"])
    slot = problem.slot_by_id()[slot_id]
    rows = []
    for p in problem.staff:
        if p.name in base_sched.get(slot_id, []) or p.name == out_name:
            continue
        trial = move(base_sched, slot_id, None, p.name)
        res = evaluate(problem, trial)
        new_v = [v for v in res["violations"] if v not in base_v]
        before = base["staff"][p.name]
        after = res["staff"][p.name]
        notes = []
        if after["overtime_hours"] > before["overtime_hours"]:
            notes.append(f"+{after['overtime_hours'] - before['overtime_hours']:g}h overtime")
        if slot.holiday:
            notes.append("stat holiday rate")
        if slot.code in p.dislikes:
            notes.append("dislikes this shift")
        if slot.code in p.prefers:
            notes.append("prefers this shift")
        if slot.date in p.requests_off:
            notes.append("asked for this day off")
        if after["quick_returns"] > before["quick_returns"]:
            notes.append("quick return")
        rows.append(
            {
                "name": p.name,
                "type": p.type.replace("_", "-"),
                "certified": "yes" if p.certified else "",
                "extra cost ($)": round(res["total_cost"] - base["total_cost"], 2),
                "rule problems": len(new_v),
                "why not": "; ".join(v.split(": ", 1)[-1] for v in new_v[:2]),
                "notes": ", ".join(notes),
            }
        )
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    return df.sort_values(["rule problems", "extra cost ($)", "name"]).reset_index(drop=True)


def sick_call(
    problem: Problem, schedule: dict, name: str, dates: list[str], locks=None, time_limit: float = 10.0
) -> dict:
    """Take someone off their shifts on these dates and refill with as few changes as possible."""
    keep = dict(locks or {})
    for s in problem.slots:
        if s.date in dates:
            keep[(s.id, name)] = 0
    res = solve(problem, time_limit=time_limit, locks=keep, previous=schedule)
    res["changes"] = schedule_changes(schedule, res["schedule"])
    return res


# ------------------------------------------------------------------ export
def summary_table(result: dict) -> pd.DataFrame:
    rows = []
    for name, s in result["staff"].items():
        rows.append(
            {
                "name": name,
                "type": s["type"].replace("_", "-"),
                "home": s["home"],
                "shifts": s["shifts"],
                **{f"week {i + 1} hours": h for i, h in enumerate(s["hours_by_week"])},
                "overtime hours": s["overtime_hours"],
                "stat holiday hours": s["holiday_hours"],
                "idle paid hours": s["unused_guaranteed_hours"],
                "weekend shifts": s["weekend_shifts"],
                "night shifts": s["night_shifts"],
                "disliked": s["disliked_shifts"],
                "requests broken": s["requests_broken"],
                "cost ($)": round(s["cost"], 2),
            }
        )
    return pd.DataFrame(rows)


def schedule_rows(problem: Problem, schedule: dict) -> pd.DataFrame:
    rows = []
    for s in problem.slots:
        for n in schedule.get(s.id, []):
            rows.append(
                {
                    "home": s.home,
                    "date": s.date,
                    "day": date.fromisoformat(s.date).strftime("%a"),
                    "shift": s.code,
                    "shift name": s.name,
                    "start": fmt_time(s.start),
                    "end": fmt_time(s.end),
                    "hours": s.hours,
                    "stat holiday": "yes" if s.holiday else "",
                    "name": n,
                }
            )
    return pd.DataFrame(rows)


def to_excel(problem: Problem, schedule: dict) -> bytes:
    result = evaluate(problem, schedule)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xl:
        overview = pd.DataFrame(
            [
                ("Period", f"{problem.dates[0]} to {problem.dates[-1]}"),
                ("Total cost ($)", round(result["total_cost"], 2)),
                ("Overtime hours", result["overtime_hours"]),
                ("Stat holiday hours", result["holiday_hours"]),
                ("Idle paid hours", result["unused_guaranteed_hours"]),
                ("Rule problems", len(result["violations"])),
                *[(f"Cost: {h} ($)", round(c, 2)) for h, c in result["cost_by_home"].items()],
            ],
            columns=["item", "value"],
        )
        overview.to_excel(xl, sheet_name="Overview", index=False)
        for home in problem.homes:
            home_grid(problem, schedule, home).fillna("").to_excel(xl, sheet_name=home[:31])
        person_grid(problem, schedule).to_excel(xl, sheet_name="By person")
        summary_table(result).to_excel(xl, sheet_name="Hours and cost", index=False)
        schedule_rows(problem, schedule).to_excel(xl, sheet_name="All shifts", index=False)
        if result["violations"]:
            pd.DataFrame({"rule problem": result["violations"]}).to_excel(
                xl, sheet_name="Rule problems", index=False
            )
        for sheet in xl.book.worksheets:
            for col in sheet.columns:
                width = max(len(str(c.value or "")) for c in col) + 2
                sheet.column_dimensions[col[0].column_letter].width = min(width, 40)
    return buf.getvalue()


def person_sheet_html(problem: Problem, schedule: dict, name: str) -> str:
    """A printable page with one person's shifts."""
    rows = schedule_rows(problem, schedule)
    mine = rows[rows["name"] == name] if not rows.empty else rows
    res = evaluate(problem, schedule)["staff"].get(name, {})
    body = (
        "".join(
            f"<tr><td>{html.escape(r['day'])} {html.escape(r['date'])}</td><td>{html.escape(r['home'])}</td>"
            f"<td>{html.escape(r['shift name'])}</td><td>{r['start']}–{r['end']}</td><td>{r['hours']:g}</td>"
            f"<td>{'stat holiday' if r['stat holiday'] else ''}</td></tr>"
            for _, r in mine.iterrows()
        )
        or "<tr><td colspan=6>No shifts this period</td></tr>"
    )
    hours = ", ".join(f"week {i + 1}: {h:g}h" for i, h in enumerate(res.get("hours_by_week", [])))
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Schedule for {html.escape(name)}</title>
<style>body{{font-family:Arial,sans-serif;margin:32px;color:#222}}table{{border-collapse:collapse;width:100%}}
td,th{{border:1px solid #ccc;padding:8px;text-align:left}}th{{background:#f2f2f2}}</style></head><body>
<h1>{html.escape(name)}</h1><p>{problem.dates[0]} to {problem.dates[-1]} · {hours}</p>
<table><tr><th>Date</th><th>Home</th><th>Shift</th><th>Time</th><th>Hours</th><th></th></tr>{body}</table>
<p style="margin-top:24px;font-size:12px;color:#666">Printed from the 24/7 Staff Scheduling Optimizer.</p>
</body></html>"""


def project_json(config: dict, staff: list[dict], schedule: dict | None, locks) -> str:
    lock_list = [[k[0], k[1], v] for k, v in (locks or {}).items()]
    return json.dumps(
        {"version": 2, "config": config, "staff": staff, "schedule": schedule, "locks": lock_list}, indent=2
    )


def load_project(text: str) -> dict:
    data = json.loads(text)
    if "config" not in data or "staff" not in data:
        raise ValueError("This file isn't a saved scheduler project")
    data["locks"] = {(a, b): int(v) for a, b, v in data.get("locks") or []}
    return data
