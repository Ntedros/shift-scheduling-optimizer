# 24/7 Staff Scheduling Optimizer

**[Try the live app](https://naod-shift-scheduler.streamlit.app)**

Builds shift schedules for group homes and other 24/7 care settings. It covers every shift, follows Manitoba employment standards, respects each person's contract and availability, and keeps labour cost as low as possible. Then a coordinator can move people by hand, handle sick calls and swaps, and export the result. It uses **Google OR-Tools** (the CP-SAT constraint solver) in Python.

Scheduling 24/7 care by hand in a spreadsheet is slow, and it's easy to miss overtime, rest or stat holiday rules until payroll catches them. This tool finds a near-optimal schedule in seconds and checks every change against every rule as you make it.

![Web app](app_screenshot.png)

## What the app does

| Tab | What you can do |
|---|---|
| **Setup** | Add homes. Design your own shifts: any start time, 1 to 16 hours, overlapping shifts, different staffing on weekdays and weekends. Set the rules. Review Manitoba stat holidays in the period. Tune priorities. |
| **Team** | Edit staff in a table or upload a CSV or Excel file: contract type, wage, certification, which homes they work at, shifts they can't work, dislike or prefer, approved leave, day-off requests, min and max hours. |
| **Schedule** | Build the schedule. Change it in an **editable grid** (click a name) or by **drag and drop** (move people between shifts one day at a time). Cost and rules are re-checked instantly. Your changes are locked, and **Re-optimize the rest** rebuilds everything else around them. Undo any change. |
| **Sick calls and swaps** | Someone calls in sick: see every possible replacement ranked by cost and rule problems, or let the app refill the gap with **the fewest changes** to everyone else's schedule. Check a shift swap before you make it. |
| **Oversight panel** (sidebar, always visible) | Health status, coverage, cost and overtime at a glance. Alerts sorted into "needs fixing", "worth a look" and "FYI": uncovered shifts, missing certified staff, rule breaks, overtime, people at the overtime line, broken day-off requests, idle paid hours, uneven weekends, stat holidays. One click fixes problems automatically. A pop-up after every change shows what it did to cost and rules. An activity log keeps track of every change. |
| **Dashboard** | Every alert in one table (downloadable), coverage by day for each home, cost by home and week, where the money goes, hours per person, and how evenly weekends and nights are shared. Compared with a coordinator-style schedule. |
| **Notify staff** | Publish the schedule when it's final. After that, the app tracks every change and writes a ready-to-send message for each person affected: which shifts they gained and lost. Copy them or download them all. Nothing is sent automatically. |
| **Save and export** | Excel workbook (a sheet per home, a by-person view, hours and cost), CSV, roster chart, a printable schedule for each person, and a project file to pick up later. |

![Drag and drop](app_drag_drop.png)

## Results on the sample data

Two homes that share some staff, 19 staff, 2 weeks over Christmas and New Year's (94 shifts, 160 positions to fill). Maple House runs three 8-hour shifts. Birch House adds a midday overlap shift on weekdays. The optimizer is compared with a **coordinator-style schedule**: fill each shift in order, full-time staff first, then part-time, then casual, without looking ahead.

| | Coordinator-style | Optimizer |
|---|---:|---:|
| Labour cost | $27,300 | **$25,177** |
| Overtime hours | 136 | **0** |
| Stat holiday premium | $1,784 | **$1,632** |
| Rule problems | 19 | **0** |
| Disliked shifts | 19 | **0** |
| Day-off requests broken | 3 | **0** |
| Quick returns | 7 | **0** |

**Saving: $2,123 (7.8%) in two weeks.** The coordinator-style schedule also left evening and night shifts without certified staff and missed weekly rest periods. The optimizer gets within about 0.3% of the proven best possible cost in 3 seconds.

## Rules

**Hard rules (never broken)**

| Rule | Source |
|---|---|
| Overtime after 8 hours a day and 40 a week at 1.5x, or averaged over the period with an averaging agreement | Manitoba Employment Standards |
| A weekly rest period of 36 hours in a row (24 for most other jobs) | Manitoba: 36 hours for residential care workers |
| Approved leave, homes a person works at, and shifts they can't work | Staff file |
| No overlapping shifts, and minimum rest between shifts | Employer policy (the Code doesn't set one) |
| Shifts per day and days in a row | Employer policy |
| Maximum weekly hours | Contracts |
| Anything a coordinator locks by hand | The coordinator |

**Costs the solver keeps low**
- Regular pay, overtime premium, and the **stat holiday premium** (extra 0.5x for hours worked on Manitoba's nine general holidays, found automatically)
- Full-time hours that are guaranteed and paid even if not scheduled
- Penalties for uncovered shifts, shifts without certified staff, disliked shifts, broken day-off requests, quick returns, hours under a contract minimum, and an uneven share of weekends and nights
- During a sick call, a penalty for each change, so the fewest people are moved

## How it works

Each yes/no decision is "does this person work this shift?" The rules become constraints and the costs become one objective in cents. CP-SAT searches for the cheapest schedule that meets every constraint. Weekly rest is modelled exactly: for each person and week the solver picks one rest window, starting either at the start of the week or at the end of one of their shifts.

Every schedule, optimized or edited by hand, is checked by a **separate rule checker** (`roster.evaluate`). The optimizer never grades its own work.

| File | What it does |
|---|---|
| `config.json` | Homes, shifts, staffing levels and rules for the sample |
| `staff.json` | Sample staff (all made up) |
| `roster.py` | Data model, Manitoba holidays, rule checker and cost model |
| `optimizer.py` | The CP-SAT model, with locks and minimal-change re-solves |
| `baseline.py` | The coordinator-style scheduler used for comparison |
| `alerts.py` | Oversight alerts, health status, coverage, and change notices for staff |
| `actions.py` | Grids, cover suggestions, sick calls, swaps, Excel and printable exports |
| `schedule.py` | Command-line tool and roster chart |
| `app.py` | Streamlit web app |
| `test_scheduler.py` | 25 tests: holidays, custom shifts, each rule, overtime math, the optimizer, locks, sick calls, exports, alerts and notices |
| `test_app.py` | 6 tests that run the web app headlessly: build, every view, lock and re-optimize, a sick call, publish and change tracking |

## Run it

```bash
pip install -r requirements.txt
streamlit run app.py                  # the web app
python schedule.py --time-limit 20    # command line: writes schedule.csv, schedule.xlsx, roster.png, comparison.md
pytest                                # run the tests
```

## Notes

- **All staff data is made up.** Names, wages and availability are sample values.
- Breaks: Manitoba requires a 30-minute break after five hours. Many 24/7 employers pay for it because staff can't leave the home, so shifts are treated as paid hours.
- General holiday pay for staff who don't work the holiday is the same under any schedule, so the app only prices the extra for hours worked.
- This is a portfolio project, not legal or payroll advice. Check current rules with [Manitoba Employment Standards](https://www.manitoba.ca/labour/standards/).

## Next steps

- [x] A web interface for coordinators, hosted online
- [x] Custom, 12-hour and overlapping shifts
- [x] Fair sharing of weekends and nights
- [x] Sick calls and swaps that change as little as possible
- [x] Several homes sharing staff
- [ ] Travel time between homes
- [ ] Shift bidding: staff pick shifts in seniority order, then the optimizer fills the rest

## Tech

`Python` `Google OR-Tools` `CP-SAT` `constraint programming` `optimization` `Streamlit` `pandas` `openpyxl` `matplotlib` `pytest`
