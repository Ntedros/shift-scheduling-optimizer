"""Web app for the 24/7 staff scheduling optimizer.

Run locally:
    pip install -r requirements.txt
    streamlit run app.py
"""

from __future__ import annotations

import copy
import hmac
import io
import json
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import matplotlib.pyplot as plt
import pandas as pd
import streamlit as st
from streamlit_sortables import sort_items

from actions import (
    EMPTY,
    changed_cells,
    day_label,
    grid_to_schedule,
    home_grid,
    load_project,
    person_sheet_html,
    project_json,
    rank_cover,
    schedule_rows,
    sick_call,
    summary_table,
    swap,
    to_excel,
)
from alerts import ICON, build_alerts, coverage, health, staff_notices
from assistant import DEFAULT_MODEL, AIError, ClaudeProvider
from baseline import greedy_schedule
from free_ai import (
    DEFAULT_CEREBRAS_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GROQ_MODEL,
    FALLBACK_CEREBRAS_MODEL,
    FALLBACK_GEMINI_MODEL,
    FALLBACK_GROQ_MODEL,
    CerebrasProvider,
    GeminiProvider,
    GroqProvider,
)
from ics_export import all_staff_zip, person_ics, safe_filename
from optimizer import solve
from roster import (
    DEFAULT_RULES,
    DEFAULT_WEIGHTS,
    ROOT,
    STAFF_TYPES,
    clean_schedule,
    evaluate,
    fmt_time,
    holidays_in_period,
    parse_time,
    problem_from_data,
    schedule_changes,
)
from schedule import roster_figure
from ui import CSS, board_html, empty_state, topbar
from whatif import STAFF_TYPES as HIRE_TYPES
from whatif import compare_rows, metrics, run_scenario

st.set_page_config(page_title="24/7 Scheduler", page_icon="📅", layout="wide")
st.markdown(CSS, unsafe_allow_html=True)

DEFAULT_CONFIG = json.loads((ROOT / "config.json").read_text())
DEFAULT_STAFF = json.loads((ROOT / "staff.json").read_text())
SS = st.session_state

TEAM_COLS = {
    "name": "name",
    "type": "type",
    "wage": "wage",
    "certified": "certified",
    "homes": "homes",
    "no_shifts": "can't work",
    "dislikes": "dislikes",
    "prefers": "prefers",
    "days_off": "approved leave",
    "requests_off": "day-off requests",
    "min_weekly_hours": "min hours/week",
    "max_weekly_hours": "max hours/week",
}
INT_RULES = {"weekly_rest_hours", "max_consecutive_days", "max_shifts_per_day"}
LIST_FIELDS = ["homes", "no_shifts", "dislikes", "prefers", "days_off", "requests_off"]


# ------------------------------------------------------------------ table <-> data
def team_df(staff: list[dict]) -> pd.DataFrame:
    rows = []
    for s in staff:
        row = {}
        for key, col in TEAM_COLS.items():
            v = s.get(key)
            row[col] = ", ".join(v) if key in LIST_FIELDS else v
        rows.append(row)
    df = pd.DataFrame(rows, columns=list(TEAM_COLS.values()))
    df["certified"] = df["certified"].fillna(False).astype(bool)
    return df


def split(value) -> list[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return []
    return [v.strip() for v in str(value).replace(";", ",").split(",") if v.strip()]


def df_to_team(df: pd.DataFrame, homes: list[str], codes: set[str]) -> tuple[list[dict], list[str]]:
    staff, problems = [], []
    for i, row in df.reset_index(drop=True).iterrows():
        name = str(row.get("name") or "").strip()
        if not name or name == "nan":
            continue
        rec = {"name": name}
        kind = str(row.get("type") or "").strip()
        if kind not in STAFF_TYPES:
            problems.append(f"Row {i + 1} ({name}): pick a type")
            kind = "casual"
        rec["type"] = kind
        try:
            rec["wage"] = float(row.get("wage"))
            if rec["wage"] <= 0:
                raise ValueError
        except (TypeError, ValueError):
            problems.append(f"{name}: wage must be a number above 0")
            rec["wage"] = 0.0
        rec["certified"] = bool(row.get("certified")) if not pd.isna(row.get("certified")) else False
        for key in LIST_FIELDS:
            rec[key] = split(row.get(TEAM_COLS[key]))
        for h in rec["homes"]:
            if h not in homes:
                problems.append(f"{name}: there's no home called '{h}'")
        for key in ("no_shifts", "dislikes", "prefers"):
            for c in rec[key]:
                if c not in codes:
                    problems.append(f"{name}: '{c}' in {TEAM_COLS[key]} isn't a shift code")
        for key in ("days_off", "requests_off"):
            good = []
            for d in rec[key]:
                try:
                    good.append(date.fromisoformat(d).isoformat())
                except ValueError:
                    problems.append(f"{name}: '{d}' should be a date like 2026-12-24")
            rec[key] = good
        for key in ("min_weekly_hours", "max_weekly_hours"):
            v = row.get(TEAM_COLS[key])
            if v is not None and not pd.isna(v) and str(v).strip() != "":
                try:
                    rec[key] = float(v)
                except ValueError:
                    problems.append(f"{name}: {TEAM_COLS[key]} must be a number")
        staff.append(rec)
    names = [s["name"] for s in staff]
    for n in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"Two people are called {n}. Names must be unique.")
    return staff, problems


def homes_df(config: dict) -> pd.DataFrame:
    return pd.DataFrame(
        [{"home": h["name"], "certified per shift": h.get("certified_needed", 0)} for h in config["homes"]]
    )


def shifts_df(home: dict) -> pd.DataFrame:
    rows = []
    for s in home["shifts"]:
        start = parse_time(s["start"])
        rows.append(
            {
                "code": s["code"],
                "name": s.get("name", s["code"]),
                "start": s["start"],
                "hours": float(s["hours"]),
                "weekday staff": int(s.get("weekday", 0)),
                "weekend staff": int(s.get("weekend", 0)),
                "certified": s.get("certified"),
                "night": bool(s.get("night", start >= 76 or start < 20)),
            }
        )
    return pd.DataFrame(rows)


def default_shifts() -> pd.DataFrame:
    return shifts_df(copy.deepcopy(DEFAULT_CONFIG["homes"][0]))


def holidays_df(holidays: dict) -> pd.DataFrame:
    return pd.DataFrame(
        [{"date": date.fromisoformat(d), "holiday": n} for d, n in sorted(holidays.items())],
        columns=["date", "holiday"],
    )


def week_label(w: int) -> str:
    first = SS.start + timedelta(days=w * 7)
    last = first + timedelta(days=6)
    return f"{first:%b} {first.day} – {last:%b} {last.day}"


def money(x: float) -> str:
    return f"-${-x:,.0f}" if x < 0 else f"+${x:,.0f}"


# ------------------------------------------------------------------ state
def load_state(config: dict, staff: list[dict], schedule=None, locks=None) -> None:
    SS.ver = SS.get("ver", 0) + 1
    SS.src = {
        "homes": homes_df(config),
        "shifts": [shifts_df(h) for h in config["homes"]],
        "team": team_df(staff),
        "holidays": holidays_df(
            config["holidays"]
            if config.get("holidays") is not None
            else holidays_in_period(date.fromisoformat(config["start_date"]), int(config["weeks"]) * 7)
        ),
    }
    SS.period = (config["start_date"], int(config["weeks"]))
    SS.start = date.fromisoformat(config["start_date"])
    SS.weeks = int(config["weeks"])
    rules = {**DEFAULT_RULES, **config.get("rules", {})}
    for k, v in rules.items():
        if k in INT_RULES:
            v = int(v)
        elif k != "averaging_agreement":
            v = float(v)
        SS[f"rule_{k}"] = bool(v) if k == "averaging_agreement" else v
    weights = {**DEFAULT_WEIGHTS, **config.get("weights", {})}
    for k, v in weights.items():
        SS[f"w_{k}"] = float(v) / 100
    SS.schedule = schedule
    SS.locks = dict(locks or {})
    SS.history = []
    SS.base_schedule = None
    SS.info = None
    SS.pending = None
    SS.published = None
    SS.log = []
    SS.toast = None


def log(text: str) -> None:
    stamp = datetime.now(ZoneInfo("America/Winnipeg")).strftime("%b %d %H:%M")
    SS.log = ([(stamp, text)] + SS.get("log", []))[:50]


def push(new: dict, note: str) -> None:
    SS.history.append((SS.schedule, dict(SS.locks)))
    SS.history = SS.history[-30:]
    SS.schedule = new
    SS.note = note
    SS.toast = note
    log(note)
    SS.ver += 1


if "src" not in SS:
    load_state(DEFAULT_CONFIG, DEFAULT_STAFF)
    SS.note = None
if SS.get("to_load"):
    # loading has to happen before any widget is drawn
    data = SS.to_load
    SS.to_load = None
    load_state(data["config"], data["staff"], data.get("schedule"), data.get("locks"))
    SS.note = data.get("note")


def k(name: str) -> str:
    return f"{name}_{SS.ver}"


# ------------------------------------------------------------------ header
header = st.empty()  # filled in once the schedule is checked

tab_sched, tab_ask, tab_whatif, tab_dash, tab_sick, tab_notify, tab_team, tab_setup, tab_save = st.tabs(
    [
        "📅 Schedule",
        "✨ Ask",
        "🧪 What-if",
        "📊 Dashboard",
        "🤒 Sick calls & swaps",
        "🔔 Notify staff",
        "👥 Team",
        "⚙️ Setup",
        "⬇️ Export & save",
    ]
)

# ------------------------------------------------------------------ setup tab
with tab_setup:
    c1, c2 = st.columns(2)
    start = c1.date_input("Schedule starts", key="start", help="Pick a Monday so each week runs Monday to Sunday.")
    weeks = c2.number_input("Weeks", 1, 6, key="weeks")
    if start.weekday() != 0:
        c1.caption("Tip: weeks are counted from this date, so a Monday start lines up with pay weeks.")
    if SS.period != (start.isoformat(), int(weeks)):
        SS.period = (start.isoformat(), int(weeks))
        SS.src["holidays"] = holidays_df(holidays_in_period(start, int(weeks) * 7))
        SS.ver += 1
        st.rerun()

    st.subheader("Homes and shifts")
    st.caption(
        "Add a row to add a home. Each shift has a code (used in the team table), a start time like 07:00, "
        "a length in hours, and how many staff you need on weekdays and weekends. Use 0 to skip a shift "
        "on those days. Shifts can be any length from 1 to 16 hours and can overlap."
    )
    homes_out = st.data_editor(
        SS.src["homes"],
        key=k("homes"),
        num_rows="dynamic",
        hide_index=True,
        column_config={
            "home": st.column_config.TextColumn("home", required=True),
            "certified per shift": st.column_config.NumberColumn(
                "certified per shift",
                min_value=0,
                max_value=5,
                step=1,
                default=1,
                help="How many staff with medication or first aid certification each shift needs",
            ),
        },
    )
    config_homes, setup_problems = [], []
    for i, row in homes_out.reset_index(drop=True).iterrows():
        name = str(row["home"] or "").strip()
        if not name or name == "nan":
            continue
        while len(SS.src["shifts"]) <= i:
            SS.src["shifts"].append(default_shifts())
        with st.expander(f"Shifts at {name}", expanded=i == 0):
            out = st.data_editor(
                SS.src["shifts"][i],
                key=k(f"shifts{i}"),
                num_rows="dynamic",
                hide_index=True,
                column_config={
                    "code": st.column_config.TextColumn("code", required=True, max_chars=4),
                    "name": st.column_config.TextColumn("name"),
                    "start": st.column_config.TextColumn("start", help="24 hour time, like 07:00 or 19:30"),
                    "hours": st.column_config.NumberColumn(
                        "hours", min_value=1, max_value=16, step=0.25, default=8
                    ),
                    "weekday staff": st.column_config.NumberColumn(
                        "weekday staff", min_value=0, max_value=20, step=1, default=1
                    ),
                    "weekend staff": st.column_config.NumberColumn(
                        "weekend staff", min_value=0, max_value=20, step=1, default=1
                    ),
                    "certified": st.column_config.NumberColumn(
                        "certified",
                        min_value=0,
                        max_value=5,
                        step=1,
                        help="Leave blank to use the home's 'certified per shift'",
                    ),
                    "night": st.column_config.CheckboxColumn("night", help="Counts toward fair sharing of nights"),
                },
            )
            shifts = []
            for _, s in out.iterrows():
                code = str(s["code"] or "").strip()
                if not code or code == "nan":
                    continue
                try:
                    parse_time(str(s["start"]))
                    hours = float(s["hours"])
                except (ValueError, TypeError) as exc:
                    setup_problems.append(f"{name} {code}: {exc}")
                    continue
                shift = {
                    "code": code,
                    "name": str(s["name"]) if s["name"] and str(s["name"]) != "nan" else code,
                    "start": str(s["start"]).strip(),
                    "hours": hours,
                    "weekday": int(s["weekday staff"] or 0),
                    "weekend": int(s["weekend staff"] or 0),
                    "night": bool(s["night"]),
                }
                if s["certified"] is not None and not pd.isna(s["certified"]):
                    shift["certified"] = int(s["certified"])
                shifts.append(shift)
            config_homes.append(
                {"name": name, "certified_needed": int(row["certified per shift"] or 0), "shifts": shifts}
            )

    st.subheader("Rules")
    r1, r2, r3 = st.columns(3)
    with r1:
        st.number_input("Hours a day before overtime", 1.0, 16.0, step=0.5, key="rule_standard_daily_hours")
        st.number_input("Hours a week before overtime", 1.0, 80.0, step=1.0, key="rule_standard_weekly_hours")
        st.number_input("Overtime rate", 1.0, 3.0, step=0.25, key="rule_overtime_multiplier")
        st.checkbox(
            "Averaging agreement",
            key="rule_averaging_agreement",
            help="With an approved averaging agreement, overtime is paid only on hours above the "
            "weekly standard averaged over the whole period, not per day.",
        )
    with r2:
        st.radio(
            "Weekly rest",
            [36, 24],
            key="rule_weekly_rest_hours",
            format_func=lambda h: f"{h} hours in a row" + (" (residential care)" if h == 36 else " (most jobs)"),
        )
        st.number_input(
            "Minimum rest between shifts (hours)",
            0.0,
            16.0,
            step=1.0,
            key="rule_min_rest_hours",
            help="Company policy. Manitoba's Code doesn't set a minimum between shifts.",
        )
        st.number_input(
            "Flag a 'quick return' under this many hours", 0.0, 24.0, step=1.0, key="rule_quick_return_hours"
        )
    with r3:
        st.number_input("Max days in a row", 1, 13, key="rule_max_consecutive_days")
        st.number_input("Max shifts per person per day", 1, 3, key="rule_max_shifts_per_day")
        st.number_input(
            "Full-time guaranteed hours a week",
            0.0,
            60.0,
            step=1.0,
            key="rule_full_time_guaranteed_hours",
            help="Full-timers are paid these hours whether or not they're scheduled. Approved leave days count as paid.",
        )
        st.number_input(
            "Stat holiday premium",
            0.0,
            2.0,
            step=0.25,
            key="rule_holiday_premium",
            help="Extra pay on top of regular wages for hours worked on a general holiday. "
            "Manitoba: 1.5x total, so 0.5 extra.",
        )

    st.subheader("Stat holidays in this period")
    st.caption(
        "Filled in from Manitoba's nine general holidays. Add or remove rows if your organization "
        "recognizes other days. Holiday pay for people who don't work is the same under any schedule, "
        "so the app only prices the extra for hours worked."
    )
    hol_out = st.data_editor(
        SS.src["holidays"],
        key=k("holidays"),
        num_rows="dynamic",
        hide_index=True,
        column_config={"date": st.column_config.DateColumn("date", required=True), "holiday": "holiday"},
    )

    with st.expander("Fine-tune priorities (how much each thing matters, in dollars)"):
        st.caption("The solver treats these like costs. Bigger number, the harder it tries to avoid it.")
        p1, p2, p3 = st.columns(3)
        p1.number_input("Each disliked shift", 0.0, 1000.0, step=5.0, key="w_disliked_shift")
        p1.number_input("Bonus for each preferred shift", 0.0, 1000.0, step=5.0, key="w_preferred_shift_bonus")
        p1.number_input("Each broken day-off request", 0.0, 1000.0, step=5.0, key="w_request_off_broken")
        p2.number_input("Each quick return", 0.0, 1000.0, step=5.0, key="w_quick_return")
        p2.number_input("Each hour under someone's minimum", 0.0, 1000.0, step=5.0, key="w_below_min_hours")
        p2.number_input(
            "Each change during a sick call",
            0.0,
            1000.0,
            step=5.0,
            key="w_change_from_previous",
            help="Used when fixing a sick call, so the app moves as few people as it can",
        )
        p3.number_input(
            "Uneven weekends (per extra shift for the busiest person)",
            0.0,
            1000.0,
            step=5.0,
            key="w_weekend_fairness",
        )
        p3.number_input(
            "Uneven nights (per extra shift for the busiest person)", 0.0, 1000.0, step=5.0, key="w_night_fairness"
        )

# build the config from the setup widgets
holidays = {}
for _, row in hol_out.iterrows():
    d = row["date"]
    if d is None or pd.isna(d):
        continue
    iso = pd.Timestamp(d).date().isoformat()
    holidays[iso] = str(row["holiday"] or "Holiday")
config = {
    "start_date": start.isoformat(),
    "weeks": int(weeks),
    "homes": config_homes,
    "rules": {key: SS[f"rule_{key}"] for key in DEFAULT_RULES},
    "weights": {
        key: (
            DEFAULT_WEIGHTS[key]
            if key in ("uncovered_shift", "missing_certified_staff")
            else round(SS[f"w_{key}"] * 100)
        )
        for key in DEFAULT_WEIGHTS
    },
    "holidays": holidays,
}
for key in ("max_consecutive_days", "max_shifts_per_day"):
    config["rules"][key] = int(config["rules"][key])
all_codes = {s["code"] for h in config_homes for s in h["shifts"]}
home_names = [h["name"] for h in config_homes]

# ------------------------------------------------------------------ team tab
with tab_team:
    st.caption(
        "One row per person. **homes**: leave blank if they can work anywhere, or list homes with commas. "
        "**can't work / dislikes / prefers**: shift codes like N or D, E. **approved leave** is a hard rule. "
        "**day-off requests** are wishes the app tries to honour. Dates look like 2026-12-24."
    )
    up = st.file_uploader("Upload a team list (CSV or Excel with the same columns)", type=["csv", "xlsx"])
    if up is not None and SS.get("team_upload") != up.file_id:
        try:
            df = pd.read_csv(up) if up.name.endswith(".csv") else pd.read_excel(up)
            missing = [c for c in ("name", "type", "wage") if c not in df.columns]
            if missing:
                st.error("The file needs these columns: " + ", ".join(missing))
            else:
                for c in TEAM_COLS.values():
                    if c not in df.columns:
                        df[c] = None
                df["certified"] = df["certified"].fillna(False).astype(bool)
                SS.src["team"] = df[list(TEAM_COLS.values())]
                SS.team_upload = up.file_id
                SS.ver += 1
                st.rerun()
        except Exception as exc:  # noqa: BLE001 - any bad file should show a message, not crash
            st.error(f"Couldn't read that file: {exc}")
    team_out = st.data_editor(
        SS.src["team"],
        key=k("team"),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        column_config={
            "name": st.column_config.TextColumn("name", required=True),
            "type": st.column_config.SelectboxColumn(
                "type", options=list(STAFF_TYPES), required=True, default="part_time"
            ),
            "wage": st.column_config.NumberColumn("wage", min_value=0.0, format="$%.2f", default=20.0),
            "certified": st.column_config.CheckboxColumn("certified", default=False),
            "min hours/week": st.column_config.NumberColumn("min hours/week", min_value=0.0),
            "max hours/week": st.column_config.NumberColumn("max hours/week", min_value=0.0),
        },
    )
    tcsv = team_df(DEFAULT_STAFF).head(0).to_csv(index=False)
    st.download_button("Download a blank team template (CSV)", tcsv, "team_template.csv", "text/csv")

staff_records, team_problems = df_to_team(team_out, home_names, all_codes)

problem = None
try:
    problem = problem_from_data(config, staff_records)
except (ValueError, KeyError, TypeError) as exc:
    setup_problems.append(str(exc))
problems = setup_problems + team_problems
if SS.schedule is not None and problem is not None:
    SS.schedule = clean_schedule(problem, SS.schedule)
    SS.locks = {
        key: v
        for key, v in SS.locks.items()
        if key[0] in problem.slot_by_id() and key[1] in problem.staff_by_name()
    }

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("Build")
    time_limit = st.slider("Solver time (seconds)", 3, 60, 10, help="Longer can find a slightly cheaper schedule.")
    keep_locks = st.checkbox("Keep my locked shifts", True, help="Locked shifts stay put when you rebuild.")
    build = st.button("Build schedule", type="primary", width="stretch", disabled=bool(problems))
    if problems:
        st.error("Fix these first:\n\n" + "\n".join(f"- {p}" for p in problems))
    if SS.locks:
        st.caption(
            f"🔒 {sum(1 for v in SS.locks.values() if v == 1)} locked in, "
            f"{sum(1 for v in SS.locks.values() if v == 0)} locked out"
        )
    if SS.history and st.button("Undo last change", width="stretch"):
        SS.schedule, SS.locks = SS.history.pop()
        SS.ver += 1
        st.rerun()


def run_solver(locks, previous=None, note="Built a new schedule"):
    with st.spinner("Finding the best schedule..."):
        try:
            info = solve(problem, time_limit=time_limit, locks=locks, previous=previous)
        except RuntimeError as exc:
            st.error(str(exc))
            return
    if SS.schedule is not None:
        push(info["schedule"], note)
    else:
        SS.schedule = info["schedule"]
        SS.note = note
        SS.toast = note
        log(note)
        SS.ver += 1
    SS.info = info
    SS.base_schedule = greedy_schedule(problem)
    st.rerun()


if build and problem is not None:
    run_solver(SS.locks if keep_locks else None)

# ------------------------------------------------------------------ shared results
result = evaluate(problem, SS.schedule) if (problem is not None and SS.schedule is not None) else None
base = evaluate(problem, SS.base_schedule) if (result and SS.base_schedule) else None
names = [p.name for p in problem.staff] if problem else []
alerts = build_alerts(problem, SS.schedule, result) if result else []

period = f"{day_label(problem.dates[0])[4:]} – {day_label(problem.dates[-1])[4:]}" if problem else ""
sub = f"{' · '.join(home_names) or 'No homes yet'} · {period} · {len(names)} staff"
pills = []
if result:
    status, lvl = health(alerts)
    pills = [
        (status, lvl),
        (f"${result['total_cost']:,.0f} labour", "muted"),
        (f"{result['overtime_hours']:g}h overtime", "muted" if not result["overtime_hours"] else "warning"),
    ]
    if SS.published is not None:
        pills.append(
            ("Published", "ok")
            if not staff_notices(problem, SS.published, SS.schedule)
            else ("Changes not sent", "warning")
        )
    else:
        pills.append(("Draft", "muted"))
else:
    pills = [("No schedule yet", "muted")]
header.markdown(topbar("24/7 Staff Scheduler", sub, pills), unsafe_allow_html=True)

# ------------------------------------------------------------------ oversight panel (sidebar)
if result:
    snap = (result["total_cost"], len(result["violations"]))
    if SS.get("toast") and SS.get("snap"):
        dc, dv = snap[0] - SS.snap[0], snap[1] - SS.snap[1]
        parts = [SS.toast.rstrip(".") + "."]
        if abs(dc) >= 0.5:
            parts.append(f"Cost {money(dc)}.")
        if dv:
            parts.append(f"Rule problems {dv:+d}.")
        st.toast(" ".join(parts), icon="🔔" if dv <= 0 else "⚠️")
    SS.toast = None
    SS.snap = snap

with st.sidebar:
    st.divider()
    st.header("Oversight")
    if not result:
        st.caption("Alerts, coverage and changes show up here once you build a schedule.")
    else:
        status, level = health(alerts)
        {"critical": st.error, "warning": st.warning, "ok": st.success}[level](status)
        o1, o2 = st.columns(2)
        o1.metric("Coverage", f"{coverage(problem, SS.schedule):.0%}")
        o2.metric("Cost", f"${result['total_cost'] / 1000:,.1f}k")
        o1.metric("Overtime", f"{result['overtime_hours']:g}h")
        o2.metric("Locked", sum(1 for v in SS.locks.values() if v == 1))
        labels = {"critical": "Needs fixing", "warning": "Worth a look", "info": "FYI"}
        for lvl in ("critical", "warning", "info"):
            items = [a for a in alerts if a["level"] == lvl]
            if not items:
                continue
            with st.expander(f"{ICON[lvl]} {labels[lvl]} ({len(items)})", expanded=lvl == "critical"):
                for a in items[:20]:
                    st.markdown(f"**{a['kind']}**: {a['message']}")
                if len(items) > 20:
                    st.caption(f"...and {len(items) - 20} more on the Dashboard")
        if any(a["level"] == "critical" for a in alerts) and st.button(
            "Fix problems automatically", width="stretch", help="Re-optimizes everything except locked shifts"
        ):
            run_solver(SS.locks, SS.schedule, "Fixed problems automatically")

        st.markdown("**Publishing**")
        if SS.published is None:
            st.caption("Not published yet. Publish to start tracking who needs to hear about changes.")
        else:
            changed = staff_notices(problem, SS.published, SS.schedule)
            if changed:
                st.warning(f"🔔 {len(changed)} people have changes since you published. See **🔔 Notify staff**.")
            else:
                st.caption(f"Published {SS.published_at}. No changes since.")
        if st.button(
            "Publish this schedule", width="stretch", disabled=bool(result["violations"]) and SS.published is None
        ):
            SS.published = copy.deepcopy(SS.schedule)
            SS.published_at = datetime.now(ZoneInfo("America/Winnipeg")).strftime("%b %d %H:%M")
            log("Published the schedule")
            st.rerun()
        if SS.log:
            with st.expander(f"Activity ({len(SS.log)})"):
                for stamp, text in SS.log[:15]:
                    st.caption(f"{stamp} · {text}")
    st.divider()
    st.caption("Portfolio project by Naod Tedros. Uses Google OR-Tools. Sample data only.")


def metric_row(res, compare=None):
    cols = st.columns(5)
    c = compare
    cols[0].metric(
        "Labour cost",
        f"${res['total_cost']:,.0f}",
        money(res["total_cost"] - c["total_cost"]) + " vs manual" if c else None,
        delta_color="inverse",
    )
    cols[1].metric(
        "Overtime hours",
        f"{res['overtime_hours']:g}",
        f"{res['overtime_hours'] - c['overtime_hours']:g}" if c else None,
        delta_color="inverse",
    )
    cols[2].metric("Stat holiday premium", f"${res['holiday_cost']:,.0f}")
    cols[3].metric(
        "Rule problems",
        len(res["violations"]),
        f"{len(res['violations']) - len(c['violations'])}" if c else None,
        delta_color="inverse",
    )
    cols[4].metric("Idle paid hours", f"{res['unused_guaranteed_hours']:g}")


def show_violations(res):
    if res["violations"]:
        st.error(f"{len(res['violations'])} rule problem(s) in this schedule")
        with st.expander("See them"):
            for v in res["violations"]:
                st.write("• " + v)
    else:
        st.success("Every shift is covered and every rule is met.")


# ------------------------------------------------------------------ schedule tab
with tab_sched:
    if problem is None:
        st.warning("Fix the setup first (see the sidebar).")
    elif SS.schedule is None:
        st.markdown(empty_state(), unsafe_allow_html=True)
        st.write("")
        if st.button("Build schedule now", type="primary", disabled=bool(problems)):
            run_solver(None)
    else:
        if SS.get("note"):
            st.caption(f"Last change: {SS.note}")
        metric_row(result, base)
        show_violations(result)

        view = st.radio(
            "View",
            ["Week board", "Edit grid", "Drag and drop", "Chart"],
            horizontal=True,
            help="Week board: see everyone's week. Edit grid: click a name to change it. "
            "Drag and drop: move people between shifts one day at a time.",
        )
        lock_edits = st.checkbox(
            "Lock my changes",
            True,
            help="Shifts you change by hand stay put when the app re-optimizes.",
        )

        def apply_manual(new, note):
            if {a: b for a, b in new.items() if b} == {a: b for a, b in SS.schedule.items() if b}:
                return
            old = SS.schedule
            push(new, note)
            if lock_edits:
                for key in changed_cells(old, new):
                    SS.locks[key] = 1
                for c in schedule_changes(old, new):
                    if c["change"] == "removed":
                        SS.locks[(f"{c['home']}|{c['date']}|{c['shift']}", c["name"])] = 0
            st.rerun()

        if view == "Week board":
            b1, b2, b3 = st.columns([2, 2, 2])
            week_names = [week_label(w) for w in range(problem.weeks)]
            week = week_names.index(
                b1.radio("Week", week_names, horizontal=True, key="board_week") or week_names[0]
            )
            home_pick = b2.selectbox("Home", ["All homes"] + problem.homes, key="board_home")
            who_pick = b3.multiselect("People", names, key="board_people", placeholder="Everyone")
            homes_shown = problem.homes if home_pick == "All homes" else [home_pick]
            st.markdown(
                board_html(problem, SS.schedule, result, week, homes_shown, SS.locks, who_pick or None),
                unsafe_allow_html=True,
            )
            st.caption("To change a shift, switch to Edit grid or Drag and drop. ★ = stat holiday, 🔒 = locked.")

        elif view == "Edit grid":
            home = st.selectbox("Home", problem.homes, key="grid_home")
            grid = home_grid(problem, SS.schedule, home)
            options = [EMPTY] + [p.name for p in problem.staff if p.can_work_home(home)]
            out = st.data_editor(
                grid,
                key=k(f"grid_{home}"),
                width="stretch",
                column_config={
                    c: st.column_config.SelectboxColumn(c, options=options, width="small") for c in grid.columns
                },
            )
            st.caption("Blank cells mean that shift isn't staffed that day. ★ marks a stat holiday.")
            new = grid_to_schedule(problem, SS.schedule, home, out)
            apply_manual(new, f"Edited the {home} grid")

        elif view == "Drag and drop":
            c1, c2 = st.columns(2)
            home = c1.selectbox("Home", problem.homes, key="dnd_home")
            day = c2.selectbox(
                "Day", problem.dates, format_func=lambda d: day_label(d, problem.holidays), key="dnd_day"
            )
            todays = [s for s in problem.slots if s.home == home and s.date == day]
            busy = {n for s in problem.slots if s.date == day for n in SS.schedule.get(s.id, [])}
            pool = [
                p.name
                for p in problem.staff
                if p.can_work_home(home) and p.name not in busy and day not in p.days_off
            ]
            containers = [{"header": "Available today", "items": pool}] + [
                {
                    "header": f"{s.name} {fmt_time(s.start)}-{fmt_time(s.end)} · needs {s.needed}",
                    "items": list(SS.schedule.get(s.id, [])),
                }
                for s in todays
            ]
            st.caption("Drag a name from the pool onto a shift, between shifts, or back to the pool.")
            moved = sort_items(containers, multi_containers=True, key=k(f"dnd_{home}_{day}"))
            if moved and [c["items"] for c in moved] != [c["items"] for c in containers]:
                new = copy.deepcopy(SS.schedule)
                for s, c in zip(todays, moved[1:]):
                    new[s.id] = list(c["items"])
                apply_manual(new, f"Moved people at {home} on {day}")
            on_leave = [p.name for p in problem.staff if day in p.days_off and p.can_work_home(home)]
            elsewhere = sorted(
                {n for s in problem.slots if s.date == day and s.home != home for n in SS.schedule.get(s.id, [])}
                & {p.name for p in problem.staff if p.can_work_home(home)}
            )
            if on_leave:
                st.caption("On approved leave: " + ", ".join(on_leave))
            if elsewhere:
                st.caption("Working at another home today: " + ", ".join(elsewhere))

        else:
            fig = roster_figure(problem, SS.schedule)
            st.pyplot(fig)
            plt.close(fig)

        st.divider()
        st.subheader("Re-optimize around your changes")
        l1, l2, l3, l4 = st.columns(4)
        close = l1.checkbox(
            "Keep other shifts close to now", False, help="Moves as few unlocked people as it can."
        )
        if l2.button("Re-optimize the rest", type="primary"):
            run_solver(SS.locks, SS.schedule if close else None, "Re-optimized around locked shifts")
        if l3.button("Lock every shift as it is now"):
            for sid, ns in SS.schedule.items():
                for n in ns:
                    SS.locks[(sid, n)] = 1
            SS.ver += 1
            st.rerun()
        if l4.button("Clear all locks", disabled=not SS.locks):
            SS.locks = {}
            SS.ver += 1
            st.rerun()
        if SS.locks:
            lock_rows = [
                {
                    "home": a.split("|")[0],
                    "date": a.split("|")[1],
                    "shift": a.split("|")[2],
                    "name": b,
                    "lock": "must work" if v == 1 else "kept off",
                }
                for (a, b), v in sorted(SS.locks.items())
            ]
            with st.expander(f"🔒 Locked shifts ({len(lock_rows)})"):
                st.dataframe(pd.DataFrame(lock_rows), hide_index=True, width="stretch")

# ------------------------------------------------------------------ sick calls tab
with tab_sick:
    if result is None:
        st.info("Build a schedule first.")
    else:
        st.subheader("Sick call")
        c1, c2 = st.columns(2)
        who = c1.selectbox("Who called in?", names, key="sick_who")
        their_days = sorted({s.date for s in problem.slots if who in SS.schedule.get(s.id, [])})
        days = c2.multiselect(
            "Which days?",
            their_days,
            default=their_days[:1],
            format_func=lambda d: day_label(d, problem.holidays),
            key=k(f"sick_days_{who}"),
        )
        if not their_days:
            st.caption(f"{who} has no shifts in this schedule.")
        if days:
            mode = st.radio(
                "How do you want to fill it?",
                ["Pick the replacement myself", "Let the app fix it with the fewest changes"],
                horizontal=True,
            )
            affected = [s for s in problem.slots if s.date in days and who in SS.schedule.get(s.id, [])]
            if mode.startswith("Pick"):
                for s in affected:
                    st.markdown(f"**{s.home} · {day_label(s.date, problem.holidays)} · {s.label}**")
                    table = rank_cover(problem, SS.schedule, s.id, who)
                    st.dataframe(table.head(8), hide_index=True, width="stretch")
                    if not table.empty:
                        cc1, cc2 = st.columns([3, 1])
                        pick = cc1.selectbox(
                            "Replacement",
                            ["(leave the shift open)"] + list(table["name"]),
                            index=1,
                            key=k(f"pick_{s.id}"),
                        )
                        if cc2.button("Apply", key=k(f"apply_{s.id}")):
                            new = copy.deepcopy(SS.schedule)
                            new[s.id] = [n for n in new[s.id] if n != who]
                            if not pick.startswith("("):
                                new[s.id].append(pick)
                                SS.locks[(s.id, pick)] = 1
                            SS.locks[(s.id, who)] = 0
                            push(new, f"{who} called in sick. Covered {s.home} {s.date} {s.code}.")
                            st.rerun()
            else:
                if st.button("Find the fix", type="primary"):
                    with st.spinner("Working out the fewest changes..."):
                        try:
                            SS.pending = sick_call(problem, SS.schedule, who, days, SS.locks, time_limit)
                            SS.pending["who"], SS.pending["days"] = who, days
                        except RuntimeError as exc:
                            st.error(str(exc))
                if SS.get("pending") and SS.pending.get("who") == who:
                    after = evaluate(problem, SS.pending["schedule"])
                    st.write(
                        f"**{len(SS.pending['changes'])} change(s).** Cost goes from "
                        f"${result['total_cost']:,.0f} to ${after['total_cost']:,.0f}. "
                        f"Rule problems: {len(after['violations'])}."
                    )
                    st.dataframe(pd.DataFrame(SS.pending["changes"]), hide_index=True, width="stretch")
                    a1, a2 = st.columns(2)
                    if a1.button("Apply these changes", type="primary"):
                        for d in SS.pending["days"]:
                            for s in problem.slots:
                                if s.date == d:
                                    SS.locks[(s.id, who)] = 0
                        push(SS.pending["schedule"], f"{who} called in sick on {', '.join(days)}")
                        SS.pending = None
                        st.rerun()
                    if a2.button("Discard"):
                        SS.pending = None
                        st.rerun()

        st.divider()
        st.subheader("Shift swap")
        slots = problem.slot_by_id()

        def shift_options(person):
            return [s.id for s in problem.slots if person in SS.schedule.get(s.id, [])]

        def shift_text(sid):
            s = slots[sid]
            return f"{day_label(s.date)} · {s.home} · {s.label}"

        s1, s2 = st.columns(2)
        a = s1.selectbox("First person", names, key="swap_a")
        a_shift = s1.selectbox("Their shift", shift_options(a), format_func=shift_text, key=k(f"swap_as_{a}"))
        b = s2.selectbox("Second person", [n for n in names if n != a], key="swap_b")
        b_opts = shift_options(b)
        b_shift = s2.selectbox(
            "Their shift (or none, to just hand the shift over)",
            [None] + b_opts,
            format_func=lambda x: "(none, give the shift away)" if x is None else shift_text(x),
            key=k(f"swap_bs_{b}"),
        )
        if a_shift:
            if b_shift:
                trial = swap(SS.schedule, a_shift, a, b_shift, b)
            else:
                trial = copy.deepcopy(SS.schedule)
                trial[a_shift] = [b if n == a else n for n in trial[a_shift]]
            check = evaluate(problem, trial)
            new_v = [v for v in check["violations"] if v not in set(result["violations"])]
            diff = check["total_cost"] - result["total_cost"]
            if new_v:
                st.warning("This swap breaks a rule:\n\n" + "\n".join(f"- {v}" for v in new_v))
            else:
                st.success(f"This swap follows every rule. Cost change: ${diff:+,.2f}")
            force = st.checkbox("Allow it anyway (manager override)", key="swap_force") if new_v else False
            if st.button("Make the swap", disabled=bool(new_v) and not force):
                for sid, n in changed_cells(SS.schedule, trial):
                    SS.locks[(sid, n)] = 1
                for c in schedule_changes(SS.schedule, trial):
                    if c["change"] == "removed":
                        SS.locks[(f"{c['home']}|{c['date']}|{c['shift']}", c["name"])] = 0
                push(trial, f"Swap between {a} and {b}")
                st.rerun()


# ------------------------------------------------------------------ dashboard tab
def secret(name: str, default=None):
    """Read a setting from Streamlit secrets, then the environment. Never shown or logged."""
    try:
        value = st.secrets.get(name)
    except Exception:  # noqa: BLE001 - no secrets file at all is normal when running locally
        value = None
    return value if value not in (None, "") else os.environ.get(name, default)


@st.cache_resource(show_spinner=False)
def claude_client(key: str):
    import anthropic

    return anthropic.Anthropic(api_key=key, timeout=45.0, max_retries=2)


@st.cache_resource(show_spinner=False)
def groq_provider(key: str, model: str, fallback: str):
    return GroqProvider(key, model, fallback)


@st.cache_resource(show_spinner=False)
def cerebras_provider(key: str, model: str, fallback: str):
    return CerebrasProvider(key, model, fallback)


@st.cache_resource(show_spinner=False)
def gemini_provider(key: str, model: str, fallback: str):
    return GeminiProvider(key, model, fallback)


def ai_provider():
    """Cerebras (free), then Gemini (free), then Groq (free), then Claude (paid), else None.

    Tests can inject one.
    """
    if SS.get("_ai_provider") is not None:
        return SS["_ai_provider"]
    if SS.get("_ai_client") is not None:
        return ClaudeProvider(SS["_ai_client"], "test")
    cerebras_key = secret("CEREBRAS_API_KEY")
    if cerebras_key:
        return cerebras_provider(
            cerebras_key,
            secret("CEREBRAS_MODEL", DEFAULT_CEREBRAS_MODEL),
            secret("CEREBRAS_FALLBACK_MODEL", FALLBACK_CEREBRAS_MODEL),
        )
    gemini_key = secret("GEMINI_API_KEY")
    if gemini_key:
        return gemini_provider(
            gemini_key,
            secret("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
            secret("GEMINI_FALLBACK_MODEL", FALLBACK_GEMINI_MODEL),
        )
    groq_key = secret("GROQ_API_KEY")
    if groq_key:
        return groq_provider(
            groq_key, secret("GROQ_MODEL", DEFAULT_GROQ_MODEL), secret("GROQ_FALLBACK_MODEL", FALLBACK_GROQ_MODEL)
        )
    claude_key = secret("ANTHROPIC_API_KEY")
    if claude_key:
        return ClaudeProvider(claude_client(claude_key), secret("ANTHROPIC_MODEL", DEFAULT_MODEL))
    return None


def lock_changes(old: dict, new: dict) -> None:
    for key in changed_cells(old, new):
        SS.locks[key] = 1
    for c in schedule_changes(old, new):
        if c["change"] == "removed":
            SS.locks[(f"{c['home']}|{c['date']}|{c['shift']}", c["name"])] = 0


EXAMPLES = [
    "Who can cover Ben's next evening shift?",
    "Is anyone close to overtime?",
    "Who is working on Christmas Day?",
    "Give Grace a day off on her first shift and find the cheapest cover.",
]

with tab_ask:
    st.subheader("Ask the scheduler")
    st.caption(
        "Ask in plain words. The assistant reads the live schedule, checks the rules and costs, and can suggest "
        "changes. Nothing changes until you press Apply."
    )
    provider = ai_provider()
    if result is None:
        st.info("Build a schedule first, then ask away.")
    elif provider is None:
        st.info(
            "**The AI assistant is off.** The app owner can turn it on for free by adding a `CEREBRAS_API_KEY` "
            "(from cloud.cerebras.ai) to the app's secrets. Everything else in the app works without it."
        )
        st.caption("Things you'll be able to ask: " + " · ".join(f"“{e}”" for e in EXAMPLES))
    else:
        passcode = secret("APP_PASSCODE")
        try:
            limit = max(1, int(secret("AI_MAX_QUESTIONS", 15)))
        except (TypeError, ValueError):
            limit = 15
        SS.setdefault("ai_history", [])
        SS.setdefault("ai_count", 0)
        if passcode and not SS.get("ai_unlocked"):
            entered = st.text_input("Passcode for the AI assistant", type="password", key="ai_pass")
            if st.button("Unlock"):
                if hmac.compare_digest(str(entered).encode(), str(passcode).encode()):
                    SS.ai_unlocked = True
                    st.rerun()
                else:
                    st.error("That passcode isn't right.")
        else:
            left = limit - SS.ai_count
            for msg in SS.ai_history:
                with st.chat_message(msg["role"], avatar="🧑‍💼" if msg["role"] == "user" else "✨"):
                    st.markdown(msg["content"])

            staged = SS.get("ai_staged")
            if staged:
                with st.container(border=True):
                    st.markdown("**Suggested change**" + (f": {staged['reason']}" if staged.get("reason") else ""))
                    st.dataframe(pd.DataFrame(staged["changes"]), hide_index=True, width="stretch")
                    st.write(
                        f"Cost change: **{money(staged['cost_change'])}** · "
                        f"Overtime change: **{staged['overtime_change']:+g}h** · "
                        f"New rule problems: **{len(staged['new_rule_problems'])}**"
                    )
                    for v in staged["new_rule_problems"]:
                        st.warning(v)
                    a1, a2 = st.columns(2)
                    if a1.button("Apply this change", type="primary", key="ai_apply"):
                        if staged["base"] != SS.schedule:
                            st.error(
                                "The schedule changed after this was suggested. Ask again so it's checked fresh."
                            )
                        else:
                            old = SS.schedule
                            push(staged["schedule"], "Applied a change suggested by the assistant")
                            lock_changes(old, staged["schedule"])
                            SS.ai_staged = None
                            st.rerun()
                    if a2.button("Discard", key="ai_discard"):
                        SS.ai_staged = None
                        st.rerun()

            if not SS.ai_history:
                cols = st.columns(len(EXAMPLES))
                for col, ex in zip(cols, EXAMPLES):
                    if col.button(ex, key=f"ex_{ex}", width="stretch"):
                        SS.ai_prefill = ex
                        st.rerun()
            question = st.chat_input(
                "Ask about the schedule..." if left > 0 else "You've used all your questions for this visit",
                disabled=left <= 0,
                max_chars=600,
            ) or SS.pop("ai_prefill", None)
            if question and left > 0:
                SS.ai_history.append({"role": "user", "content": question})
                SS.ai_count += 1
                with st.spinner("Checking the schedule..."):
                    try:
                        out = provider.ask(problem, SS.schedule, SS.ai_history[:-1], question)
                        SS.ai_history.append({"role": "assistant", "content": out["reply"]})
                        if out["staged"]:
                            SS.ai_staged = {**out["staged"], "base": copy.deepcopy(SS.schedule)}
                        log(f"Asked the assistant: {question[:60]}")
                    except AIError as exc:
                        SS.ai_history.append({"role": "assistant", "content": "⚠️ " + str(exc)})
                    except Exception:  # noqa: BLE001 - never crash the app over the AI
                        SS.ai_history.append(
                            {
                                "role": "assistant",
                                "content": "⚠️ Something went wrong with the AI. The rest of the app still works.",
                            }
                        )
                st.rerun()
            c1, c2 = st.columns([3, 1])
            c1.caption(
                f"Powered by {provider.label}. {max(0, left)} of {limit} questions left this visit. "
                "Answers can be wrong, so check before you apply."
                + (
                    " On Google's free plan, questions may be used to improve Google's products."
                    if isinstance(provider, GeminiProvider)
                    else ""
                )
            )
            if SS.ai_history and c2.button("Clear chat"):
                SS.ai_history, SS.ai_staged = [], None
                st.rerun()

with tab_whatif:
    st.subheader("What-if scenarios")
    st.caption(
        "Try a change, rebuild the schedule behind the scenes, and compare it with what you have now. "
        "Your real schedule doesn't change unless you press Adopt."
    )
    if result is None:
        st.info("Build a schedule first so there's something to compare with.")
    else:
        SS.setdefault("scenarios", [])
        shift_opts = [
            f"{h['name']} · {s['code']} ({s.get('name', s['code'])})" for h in config_homes for s in h["shifts"]
        ]
        with st.form("whatif_form"):
            sc_name = st.text_input("Scenario name", f"Scenario {len(SS.scenarios) + 1}", max_chars=40)
            w1, w2, w3 = st.columns(3)
            with w1:
                st.markdown("**Hire staff**")
                hire_n = st.number_input("How many", 0, 5, 0)
                hire_type = st.selectbox("Type", list(HIRE_TYPES), format_func=lambda x: x.replace("_", "-"))
                hire_wage = st.number_input("Wage ($/h)", 15.0, 60.0, 21.0, step=0.25)
                hire_homes = st.multiselect("Homes", home_names, placeholder="Any home")
                hire_cert = st.checkbox("Certified", True)
            with w2:
                st.markdown("**Change staffing**")
                dem_shift = st.selectbox("Shift", ["No change"] + shift_opts)
                dem_wd = st.number_input("Weekday staff +/-", -3, 3, 0)
                dem_we = st.number_input("Weekend staff +/-", -3, 3, 0)
                st.markdown("**Shift pattern**")
                h12 = st.selectbox(
                    "Switch a home to 12-hour shifts",
                    ["No change"] + home_names,
                    help="Replaces that home's shifts with 07:00 and 19:00 twelve-hour shifts",
                )
            with w3:
                st.markdown("**Rules and pay**")
                avg = st.selectbox("Averaging agreement", ["No change", "On", "Off"])
                rest = st.selectbox("Weekly rest", ["No change", "36 hours", "24 hours"])
                maxd = st.selectbox("Max days in a row", ["No change", 4, 5, 6, 7])
                wage_pct = st.slider("Change all wages (%)", -20, 20, 0)
            go = st.form_submit_button("Run scenario", type="primary")
        if go:
            scenario = {"name": sc_name.strip() or f"Scenario {len(SS.scenarios) + 1}", "rules": {}}
            if hire_n:
                scenario["add_staff"] = [
                    {
                        "type": hire_type,
                        "count": hire_n,
                        "wage": hire_wage,
                        "homes": hire_homes,
                        "certified": hire_cert,
                    }
                ]
            if dem_shift != "No change" and (dem_wd or dem_we):
                home_part, code_part = dem_shift.split(" · ", 1)
                scenario["demand"] = [
                    {
                        "home": home_part,
                        "code": code_part.split(" (")[0],
                        "weekday_delta": dem_wd,
                        "weekend_delta": dem_we,
                    }
                ]
            if h12 != "No change":
                scenario["twelve_hour_home"] = h12
            if avg != "No change":
                scenario["rules"]["averaging_agreement"] = avg == "On"
            if rest != "No change":
                scenario["rules"]["weekly_rest_hours"] = int(rest.split()[0])
            if maxd != "No change":
                scenario["rules"]["max_consecutive_days"] = int(maxd)
            if wage_pct:
                scenario["wage_pct"] = wage_pct
            with st.spinner("Building the scenario schedule..."):
                out = run_scenario(config, staff_records, scenario, time_limit=time_limit)
            if "error" in out:
                st.error(f"Couldn't run that scenario: {out['error']}")
            else:
                SS.scenarios = (SS.scenarios + [out])[-4:]
                log(f"Ran what-if: {out['name']}")
                st.rerun()

        if SS.scenarios:
            now = metrics(problem, SS.schedule)
            st.markdown("**Side by side** (change from now in brackets)")
            st.dataframe(pd.DataFrame(compare_rows(now, SS.scenarios)), hide_index=True, width="stretch")
            for i, sc in enumerate(SS.scenarios):
                with st.expander(f"{sc['name']}: what changed"):
                    for n in sc.get("notes", []):
                        st.write("• " + n)
                    if sc.get("status") == "FEASIBLE":
                        st.caption(
                            "Good schedule found in the time limit. A longer solver time may find a slightly cheaper one."
                        )
                    b1, b2 = st.columns(2)
                    if b1.button("Adopt this scenario", key=f"adopt_{i}", type="primary"):
                        SS.to_load = {
                            "config": sc["config"],
                            "staff": sc["staff"],
                            "schedule": sc["schedule"],
                            "locks": {},
                            "note": f"Adopted what-if scenario: {sc['name']}",
                        }
                        SS.scenarios = []
                        st.rerun()
                    if b2.button("Remove", key=f"rm_{i}"):
                        SS.scenarios.pop(i)
                        st.rerun()
        else:
            st.caption(
                "Ideas: hire one certified full-timer, add a second awake night staff, "
                "or try 12-hour shifts with an averaging agreement."
            )

with tab_dash:
    if result is None:
        st.info("Build a schedule first.")
    else:
        metric_row(result, base)
        st.markdown("**Oversight: everything worth knowing**")
        if alerts:
            levels = st.multiselect(
                "Show",
                ["critical", "warning", "info"],
                default=["critical", "warning"],
                key="alert_levels",
                format_func=lambda lvl: {
                    "critical": "🔴 Needs fixing",
                    "warning": "🟠 Worth a look",
                    "info": "🔵 FYI",
                }[lvl],
            )
            table = pd.DataFrame([a for a in alerts if a["level"] in levels])
            if table.empty:
                st.caption("Nothing at these levels.")
            else:
                table["level"] = table["level"].map(lambda lvl: f"{ICON[lvl]} {lvl}")
                st.dataframe(table[["level", "kind", "message"]], hide_index=True, width="stretch")
                st.download_button("Download alerts (CSV)", table.to_csv(index=False), "alerts.csv", "text/csv")
        else:
            st.success("No alerts.")
        st.markdown("**Coverage by day** (staff on shift / staff needed)")
        cov = {}
        for s in problem.slots:
            row = cov.setdefault(day_label(s.date, problem.holidays), {})
            have, need = row.get(s.home, (0, 0))
            row[s.home] = (have + min(len(SS.schedule.get(s.id, [])), s.needed), need + s.needed)
        cov_df = pd.DataFrame(
            {d: {h: f"{a}/{b}" + ("" if a == b else " ⚠️") for h, (a, b) in r.items()} for d, r in cov.items()}
        )
        st.dataframe(cov_df, width="stretch")
        summary = summary_table(result)
        d1, d2 = st.columns(2)
        with d1:
            st.markdown("**Cost by home**")
            st.bar_chart(
                pd.Series(result["cost_by_home"], name="cost ($)"), horizontal=True, height=220, color="#4f46e5"
            )
        with d2:
            st.markdown("**Cost by week**")
            st.bar_chart(
                pd.Series(
                    result["cost_by_week"], index=[f"Week {i + 1}" for i in range(problem.weeks)], name="cost ($)"
                ),
                height=220,
                color="#4f46e5",
            )
        st.markdown("**Hours per person, by week**")
        week_cols = [c for c in summary.columns if c.startswith("week ")]
        st.bar_chart(summary.set_index("name")[week_cols], stack=True)
        f1, f2 = st.columns(2)
        with f1:
            st.markdown("**Fair share: weekends and nights**")
            st.bar_chart(
                summary.set_index("name")[["weekend shifts", "night shifts"]],
                stack=False,
                color=["#f59e0b", "#7c3aed"],
            )
        with f2:
            st.markdown("**Where the money goes**")
            parts = pd.Series(
                {
                    "Regular pay": result["regular_pay"],
                    "Overtime premium": result["overtime_cost"],
                    "Stat holiday premium": result["holiday_cost"],
                    "Idle paid hours": result["unused_guaranteed_cost"],
                },
                name="$",
            )
            st.bar_chart(parts, horizontal=True, color="#4f46e5")
        st.markdown("**Every person**")
        st.dataframe(summary, hide_index=True, width="stretch")
        if base:
            st.markdown("**Compared with a coordinator-style schedule** (filled shift by shift, no look-ahead)")
            comp = pd.DataFrame(
                {
                    "Coordinator-style": [
                        f"${base['total_cost']:,.0f}",
                        f"{base['overtime_hours']:g}",
                        len(base["violations"]),
                        base["disliked_shifts"],
                        base["requests_broken"],
                        base["quick_returns"],
                    ],
                    "This schedule": [
                        f"${result['total_cost']:,.0f}",
                        f"{result['overtime_hours']:g}",
                        len(result["violations"]),
                        result["disliked_shifts"],
                        result["requests_broken"],
                        result["quick_returns"],
                    ],
                },
                index=[
                    "Labour cost",
                    "Overtime hours",
                    "Rule problems",
                    "Disliked shifts",
                    "Day-off requests broken",
                    "Quick returns",
                ],
            )
            st.table(comp.astype(str))

# ------------------------------------------------------------------ save tab
with tab_notify:
    if result is None:
        st.info("Build a schedule first.")
    elif SS.published is None:
        st.info(
            "Press **Publish this schedule** in the sidebar when the schedule is final. "
            "After that, any change you make is tracked here, with a ready-to-send message for each person affected."
        )
    else:
        notices = staff_notices(problem, SS.published, SS.schedule)
        st.caption(f"Changes since you published on {SS.published_at}.")
        if not notices:
            st.success("Nobody needs to be told anything. The schedule matches what you published.")
        else:
            st.warning(f"{len(notices)} people need to hear about a change.")
            st.caption(
                "Copy each message into a text, email or your scheduling app. Nothing is sent automatically. "
                "When everyone has been told, publish again to reset the list."
            )
            for person, text in notices.items():
                with st.expander(f"🔔 {person}", expanded=len(notices) <= 3):
                    st.code(text, language=None)
                    st.download_button(
                        f"Updated calendar file for {person} (.ics)",
                        person_ics(problem, SS.schedule, person),
                        f"shifts_{safe_filename(person)}.ics",
                        "text/calendar",
                        key=f"ics_notify_{person}",
                        help="Re-importing it updates their calendar instead of adding duplicates",
                    )
            everything = "\n\n----------\n\n".join(f"To: {p}\n\n{t}" for p, t in notices.items())
            n1, n2 = st.columns(2)
            n1.download_button("Download all messages (.txt)", everything, "schedule_changes.txt", "text/plain")
            if n2.button("Everyone's been told: publish the current schedule", type="primary"):
                SS.published = copy.deepcopy(SS.schedule)
                SS.published_at = datetime.now(ZoneInfo("America/Winnipeg")).strftime("%b %d %H:%M")
                log(f"Told {len(notices)} people about changes and re-published")
                st.rerun()

with tab_save:
    st.subheader("Save or open a project")
    st.caption("A project file keeps your setup, team, schedule and locks so you can pick up later.")
    proj = project_json(config, staff_records, SS.schedule, SS.locks)
    st.download_button("Save project (.json)", proj, "scheduler_project.json", "application/json")
    pf = st.file_uploader("Open a saved project", type=["json"], key="proj_up")
    if pf is not None and SS.get("proj_loaded") != pf.file_id:
        try:
            data = load_project(pf.getvalue().decode("utf-8"))
            SS.proj_loaded = pf.file_id
            SS.to_load = {**data, "note": "Opened a saved project"}
            st.rerun()
        except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            st.error(f"Couldn't open that project: {exc}")
    if st.button("Start over with the sample data"):
        SS.to_load = {"config": DEFAULT_CONFIG, "staff": DEFAULT_STAFF, "note": None}
        st.rerun()

    st.subheader("Export")
    if result is None:
        st.info("Build a schedule to export it.")
    else:
        e1, e2, e3, e4 = st.columns(4)
        e1.download_button(
            "Excel workbook",
            to_excel(problem, SS.schedule),
            "schedule.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            help="A sheet per home, a by-person view, hours and cost, and every shift",
        )
        e2.download_button(
            "Shifts (CSV)", schedule_rows(problem, SS.schedule).to_csv(index=False), "schedule.csv", "text/csv"
        )
        e3.download_button(
            "Hours and cost (CSV)", summary_table(result).to_csv(index=False), "staff_summary.csv", "text/csv"
        )
        fig = roster_figure(problem, SS.schedule)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=150)
        plt.close(fig)
        e4.download_button("Roster chart (PNG)", buf.getvalue(), "roster.png", "image/png")

        st.subheader("Calendar files")
        st.caption(
            "Staff open the file on their phone or computer and their shifts land in Google, Apple or Outlook "
            "calendar, in Winnipeg time. Importing an updated file later updates the shifts instead of doubling them."
        )
        c1, c2 = st.columns(2)
        cal_who = c1.selectbox("Person", names, key="ics_who")
        c1.download_button(
            f"Download {cal_who}'s calendar (.ics)",
            person_ics(problem, SS.schedule, cal_who),
            f"shifts_{safe_filename(cal_who)}.ics",
            "text/calendar",
        )
        c2.write("")
        c2.write("")
        c2.download_button(
            "Everyone's calendars (.zip)",
            all_staff_zip(problem, SS.schedule),
            "staff_calendars.zip",
            "application/zip",
        )

        st.subheader("Printable schedule for one person")
        person = st.selectbox("Person", names, key="print_who")
        page = person_sheet_html(problem, SS.schedule, person)
        st.download_button(
            f"Download {person}'s schedule (open it and print)", page, f"schedule_{person}.html", "text/html"
        )
        rows = schedule_rows(problem, SS.schedule)
        mine = rows[rows["name"] == person] if not rows.empty else rows
        st.dataframe(
            mine[["day", "date", "home", "shift name", "start", "end", "hours", "stat holiday"]]
            if not mine.empty
            else mine,
            hide_index=True,
            width="stretch",
        )
