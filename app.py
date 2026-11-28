"""Web app for the 24/7 staff scheduling optimizer.

Run locally:
    pip install -r requirements.txt
    streamlit run app.py
"""

from __future__ import annotations

import copy
import io
import json
from datetime import date

import matplotlib.pyplot as plt
import pandas as pd
import streamlit as st

from baseline import greedy_schedule
from optimizer import solve
from roster import ROOT, evaluate, problem_from_data
from schedule import roster_figure

st.set_page_config(page_title="24/7 Staff Scheduling Optimizer", layout="wide")

DEFAULT_CONFIG = json.loads((ROOT / "config.json").read_text())
DEFAULT_STAFF = json.loads((ROOT / "staff.json").read_text())
SHIFT_CODES = [s["code"] for s in DEFAULT_CONFIG["shifts"]]
STAFF_TYPES = ["full_time", "part_time", "casual"]


# ------------------------------------------------------------------ helpers
def staff_to_table(staff: list[dict]) -> pd.DataFrame:
    rows = []
    for s in staff:
        rows.append(
            {
                "name": s["name"],
                "type": s["type"],
                "wage": s["wage"],
                "certified": s["certified"],
                "can't work": ", ".join(s.get("no_shifts", [])),
                "dislikes": ", ".join(s.get("dislikes", [])),
                "days off": ", ".join(s.get("days_off", [])),
                "min hours/week": s.get("min_weekly_hours"),
                "max hours/week": s.get("max_weekly_hours"),
            }
        )
    return pd.DataFrame(rows)


def split_list(value) -> list[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return []
    return [v.strip() for v in str(value).replace(";", ",").split(",") if v.strip()]


def table_to_staff(df: pd.DataFrame) -> tuple[list[dict], list[str]]:
    """Turn the edited table back into staff records, collecting any input problems."""
    staff, problems = [], []
    for i, row in df.iterrows():
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        rec = {
            "name": name,
            "type": row["type"] if row["type"] in STAFF_TYPES else "casual",
            "wage": float(row["wage"]) if pd.notna(row["wage"]) else 0.0,
            "certified": bool(row["certified"])
            if pd.notna(row["certified"])
            else False,
            "no_shifts": [c.upper() for c in split_list(row["can't work"])],
            "dislikes": [c.upper() for c in split_list(row["dislikes"])],
            "days_off": split_list(row["days off"]),
        }
        for col, key in (
            ("min hours/week", "min_weekly_hours"),
            ("max hours/week", "max_weekly_hours"),
        ):
            if pd.notna(row[col]):
                rec[key] = int(row[col])
        for code in rec["no_shifts"] + rec["dislikes"]:
            if code not in SHIFT_CODES:
                problems.append(
                    f"{name}: unknown shift code '{code}' (use {', '.join(SHIFT_CODES)})"
                )
        for d in rec["days_off"]:
            try:
                date.fromisoformat(d)
            except ValueError:
                problems.append(f"{name}: '{d}' is not a date like 2026-01-12")
        if rec["wage"] <= 0:
            problems.append(f"{name}: wage must be above 0")
        staff.append(rec)
    names = [s["name"] for s in staff]
    if len(set(names)) != len(names):
        problems.append("Each staff member needs a unique name.")
    if not staff:
        problems.append("Add at least one staff member.")
    return staff, problems


def to_csv(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False).encode()


# ------------------------------------------------------------------ sidebar: settings
st.sidebar.header("Schedule settings")
start = st.sidebar.date_input(
    "Start date (a Monday works best)", date.fromisoformat(DEFAULT_CONFIG["start_date"])
)
weeks = st.sidebar.slider("Weeks", 1, 4, DEFAULT_CONFIG["weeks"])

st.sidebar.subheader("Staff needed per shift")
needs = {}
for kind in ("weekday", "weekend"):
    cols = st.sidebar.columns(len(SHIFT_CODES))
    needs[kind] = {
        code: cols[i].number_input(
            f"{kind.title()} {code}",
            0,
            10,
            DEFAULT_CONFIG["staff_needed"][kind][code],
            key=f"{kind}_{code}",
        )
        for i, code in enumerate(SHIFT_CODES)
    }
certified = st.sidebar.number_input(
    "Certified staff needed on every shift",
    0,
    5,
    DEFAULT_CONFIG["certified_needed_per_shift"],
)

st.sidebar.subheader("Rules")
rules = DEFAULT_CONFIG["rules"]
rest = st.sidebar.radio(
    "Weekly rest period",
    [36, 24],
    index=[36, 24].index(rules["weekly_rest_hours"]),
    format_func=lambda h: f"{h} hours in a row",
    help="Manitoba: 24 hours for most employees, 36 for residential care workers.",
)
no_b2b = st.sidebar.checkbox("No back-to-back shifts", rules["no_back_to_back_shifts"])
max_days = st.sidebar.slider("Max days in a row", 3, 7, rules["max_consecutive_days"])
guaranteed = st.sidebar.number_input(
    "Full-time guaranteed hours a week", 0, 60, rules["full_time_guaranteed_hours"]
)
time_limit = st.sidebar.slider("Solver time limit (seconds)", 5, 60, 20)

# ------------------------------------------------------------------ main page
st.title("24/7 Staff Scheduling Optimizer")
st.write(
    "Builds the lowest-cost schedule that covers every shift, follows Manitoba overtime and weekly rest rules, "
    "and respects each person's contract and availability. Edit the team below, then press **Build schedule**."
)
shift_help = "  \n".join(
    f"**{s['code']}** = {s['name']}, {s['start']} for {s['hours']} h"
    for s in DEFAULT_CONFIG["shifts"]
)
st.caption(shift_help.replace("  \n", " · "))

st.subheader("Team")
st.caption(
    "Shift codes go in *can't work* and *dislikes* (for example `N` or `D, E`). Days off are dates like `2026-01-12`. "
    "All sample staff are made up."
)
edited = st.data_editor(
    staff_to_table(DEFAULT_STAFF),
    num_rows="dynamic",
    use_container_width=True,
    hide_index=True,
    column_config={
        "type": st.column_config.SelectboxColumn(options=STAFF_TYPES, required=True),
        "wage": st.column_config.NumberColumn(
            "wage ($/h)", min_value=0.0, step=0.25, format="$%.2f"
        ),
        "certified": st.column_config.CheckboxColumn(),
        "min hours/week": st.column_config.NumberColumn(
            min_value=0, max_value=60, step=8
        ),
        "max hours/week": st.column_config.NumberColumn(
            min_value=0, max_value=60, step=8
        ),
    },
    key="team",
)

if st.button("Build schedule", type="primary"):
    staff, problems = table_to_staff(edited)
    if problems:
        for p in problems:
            st.error(p)
        st.stop()

    config = copy.deepcopy(DEFAULT_CONFIG)
    config.update(
        start_date=start.isoformat(),
        weeks=weeks,
        staff_needed=needs,
        certified_needed_per_shift=certified,
    )
    config["rules"].update(
        weekly_rest_hours=rest,
        no_back_to_back_shifts=no_b2b,
        max_consecutive_days=max_days,
        full_time_guaranteed_hours=guaranteed,
    )
    try:
        problem = problem_from_data(config, staff)
        with st.spinner("Searching for the best schedule..."):
            solved = solve(problem, time_limit=time_limit, workers=4)
    except (
        ValueError,
        RuntimeError,
        TypeError,
        KeyError,
    ) as err:  # readable message, not a stack trace
        st.error(f"Couldn't build a schedule: {err}")
        st.stop()
    st.session_state["result"] = {
        "problem": problem,
        "solved": solved,
        "opt": evaluate(problem, solved["schedule"]),
        "base": evaluate(problem, greedy_schedule(problem)),
    }

result = st.session_state.get("result")
if result:
    problem, solved, opt, base = (
        result["problem"],
        result["solved"],
        result["opt"],
        result["base"],
    )
    saving = base["total_cost"] - opt["total_cost"]

    st.divider()
    st.subheader("Result")
    if opt["valid"]:
        st.success(
            f"Every shift is covered and every rule is met. "
            f"The solver says this schedule is **{solved['status'].lower()}** ({solved['seconds']} s)."
        )
    else:
        st.warning(
            "Some shifts can't be filled with this team and these rules. Details below."
        )
        for v in opt["violations"]:
            st.write(f"- {v}")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric(
        "Labour cost",
        f"${opt['total_cost']:,.0f}",
        f"-${saving:,.0f} vs coordinator-style",
        delta_color="inverse",
    )
    c2.metric(
        "Overtime hours",
        opt["overtime_hours"],
        f"{opt['overtime_hours'] - base['overtime_hours']}",
        delta_color="inverse",
    )
    c3.metric(
        "Rule problems",
        len(opt["violations"]),
        f"{len(opt['violations']) - len(base['violations'])}",
        delta_color="inverse",
    )
    c4.metric(
        "Disliked shifts",
        opt["disliked_shifts"],
        f"{opt['disliked_shifts'] - base['disliked_shifts']}",
        delta_color="inverse",
    )

    fig = roster_figure(problem, solved["schedule"])
    st.pyplot(fig)
    png = io.BytesIO()
    fig.savefig(png, dpi=150, format="png")
    plt.close(fig)

    tab1, tab2, tab3 = st.tabs(
        [
            "Hours and cost by person",
            "Shift list",
            "Compared with a coordinator-style schedule",
        ]
    )
    with tab1:
        people = pd.DataFrame(
            [
                {
                    "staff": n,
                    "type": s["type"],
                    **{
                        f"week {i + 1} hours": h
                        for i, h in enumerate(s["hours_by_week"])
                    },
                    "overtime hours": s["overtime_hours"],
                    "disliked shifts": s["disliked_shifts"],
                    "cost": s["cost"],
                }
                for n, s in opt["staff"].items()
            ]
        )
        st.dataframe(
            people,
            hide_index=True,
            use_container_width=True,
            column_config={"cost": st.column_config.NumberColumn(format="$%.2f")},
        )
    with tab2:
        shifts = pd.DataFrame(
            [
                {
                    "date": s.date.isoformat(),
                    "day": s.date.strftime("%a"),
                    "shift": s.code,
                    "needed": s.needed,
                    "staff": ", ".join(solved["schedule"][s.index]),
                }
                for s in problem.slots
            ]
        )
        st.dataframe(shifts, hide_index=True, use_container_width=True)
    with tab3:
        st.write(
            "The comparison fills each shift in time order, full-time staff first, then part-time, then casual, "
            "without looking ahead. That's roughly how a careful coordinator fills a spreadsheet."
        )
        st.table(
            pd.DataFrame(
                {
                    "Coordinator-style": [
                        f"${base['total_cost']:,.0f}",
                        base["overtime_hours"],
                        len(base["violations"]),
                        base["disliked_shifts"],
                    ],
                    "Optimizer": [
                        f"${opt['total_cost']:,.0f}",
                        opt["overtime_hours"],
                        len(opt["violations"]),
                        opt["disliked_shifts"],
                    ],
                },
                index=[
                    "Labour cost",
                    "Overtime hours",
                    "Rule problems",
                    "Disliked shifts",
                ],
            )
        )
        if base["violations"]:
            st.write("Rule problems in the coordinator-style schedule:")
            for v in base["violations"]:
                st.write(f"- {v}")

    d1, d2, d3 = st.columns(3)
    d1.download_button(
        "Download shift list (CSV)", to_csv(shifts), "schedule.csv", "text/csv"
    )
    d2.download_button(
        "Download hours and cost (CSV)", to_csv(people), "staff_summary.csv", "text/csv"
    )
    d3.download_button(
        "Download roster chart (PNG)", png.getvalue(), "roster.png", "image/png"
    )

st.divider()
st.caption(
    "Portfolio project by Naod Tedros. Sample data only. Not legal advice: check current rules with "
    "[Manitoba Employment Standards](https://www.manitoba.ca/labour/standards/). "
    "[Source code](https://github.com/Ntedros/shift-scheduling-optimizer)"
)
