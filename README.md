# 24/7 Staff Scheduling Optimizer

**[Try the live app](https://naod-shift-scheduler.streamlit.app)**

Builds a two-week schedule for a 24/7 group home that covers every shift, follows Manitoba employment standards, respects each person's contract and availability, and keeps labour cost as low as possible. It uses **Google OR-Tools** (the CP-SAT constraint solver) in Python.

Scheduling 24/7 care by hand in a spreadsheet is slow, and it's easy to miss overtime or rest rules until payroll catches them. This tool finds the best schedule in under a second and checks it against every rule.

![Optimized roster](roster.png)

## Web app

A browser app lets a coordinator edit the team and rules, press **Build schedule**, and download the results, with no coding needed.

![Web app](app_screenshot.png)

- Edit staff in a table: contract type, wage, certification, shifts they can't work or dislike, days off, minimum and maximum hours
- Change staffing levels for weekdays and weekends, the weekly rest rule (24 or 36 hours), back-to-back shifts, days in a row, and guaranteed hours
- See cost, overtime, rule problems and the colour-coded roster, compared with a coordinator-style schedule
- Download the shift list and hours as CSV, and the roster as PNG
- If the team can't cover every shift, the app says exactly which shifts are short instead of crashing

```bash
pip install -r requirements.txt
streamlit run app.py
```

## Results on the sample home

12 staff, 3 shifts a day, 2 weeks (42 shifts, 84 staff positions to fill). The optimizer is compared with a **coordinator-style schedule**: fill each shift in order, full-time staff first, then part-time, then casual, without looking ahead.

| | Coordinator-style schedule | Optimizer |
|---|---|---|
| Labour cost | $16,028 | **$14,694** |
| Overtime hours | 88 | **0** |
| Rule problems | 8 | **0** |
| Disliked shifts | 14 | **0** |
| Quick returns (8 h between shifts) | 2 | **0** |

**Saving: $1,334 (8.3%) in two weeks for one home.** The coordinator-style schedule also left two night shifts without certified staff, missed a weekly rest period, and gave part-time staff fewer hours than their contracts guarantee.

The solver proves its schedule is **optimal**: no cheaper schedule that follows all the rules exists. A 4-week schedule solves in about half a second.

## What it handles

**Hard rules (never broken)**

| Rule | Source |
|---|---|
| Overtime after 40 hours a week, at 1.5 times regular pay | Manitoba Employment Standards |
| A weekly rest period of at least 36 consecutive hours | Manitoba: 24 hours for most employees, 36 for residential care workers. Set in `config.json` |
| Availability, approved days off, and shifts a person can't work | Staff file |
| At most one shift a day, and no back-to-back shifts | Employer policy setting |
| At most 6 days in a row | Employer policy setting |
| Part-time minimum and maximum weekly hours | Contracts |

**Goals the solver balances**
- Every shift filled, with at least one certified staff member (for example, for medication administration)
- Lowest total labour cost, counting overtime and full-time hours that are guaranteed and paid even if not scheduled
- Fewer shifts people dislike
- Fewer "quick returns", like a night shift followed by an evening shift the same day

If a shift truly can't be filled (for example, nobody is available), the tool still produces a schedule and lists exactly which shifts are short, instead of failing.

## How it works

The problem is modelled as **constraint programming**. Each yes/no decision is "does this person work this shift?" (12 staff x 42 shifts = 504 decisions). The rules become constraints, and the costs become one objective, measured in cents. CP-SAT searches for the cheapest schedule that satisfies every constraint and proves it's optimal.

Every schedule, optimized or not, is then checked by a **separate rule checker** (`roster.evaluate`). The optimizer never grades its own work.

| File | What it does |
|---|---|
| `config.json` | Shifts, staffing needs by weekday and weekend, rules, and penalties |
| `staff.json` | Sample staff: contract type, wage, certification, availability, dislikes, days off |
| `roster.py` | Loads the data, builds the shift list, and checks any schedule against every rule |
| `optimizer.py` | The OR-Tools CP-SAT model |
| `baseline.py` | The coordinator-style scheduler used for comparison |
| `schedule.py` | Command-line tool: solves, compares, and writes the outputs |
| `app.py` | Streamlit web app |
| `test_scheduler.py` | 15 tests: each rule, the overtime math, gaps, and the optimizer itself |
| `test_app.py` | 3 tests that run the web app headlessly: it loads, it builds a schedule, and it handles impossible settings |

## Run it

```bash
pip install -r requirements.txt
python schedule.py                    # solve the sample home
python schedule.py --time-limit 60    # give the solver more time on bigger problems
pytest                                # run the tests
```

Outputs: `schedule.csv` (who works each shift), `staff_summary.csv` (hours, overtime and cost per person), `roster.png`, and `comparison.md`.

### Use your own data

Edit `config.json` for your shifts, staffing levels and rules, and `staff.json` for your team. You can change, for example:
- `weekly_rest_hours`: 24 or 36
- `staff_needed`: different levels for weekdays and weekends
- `certified_needed_per_shift`
- penalties, to weigh cost against staff preferences

## Notes

- **All staff data is made up.** Names, wages and availability are sample values.
- Breaks: Manitoba requires a 30-minute unpaid break after five hours. Employers can choose to pay for breaks, which is common in 24/7 care where staff can't leave the home. This model treats shifts as 8 paid hours.
- This version assumes equal-length shifts that cover the day (3 x 8 hours). Overtime averaging permits and union agreements are out of scope.
- This is a portfolio project, not legal advice. Check current rules with [Manitoba Employment Standards](https://www.manitoba.ca/labour/standards/).

## Next steps

- [ ] Fairness: share weekend and night shifts evenly
- [ ] Shift swaps and call-in replacements, rescheduling only what changed
- [ ] 12-hour and split shifts
- [x] A simple web interface for coordinators
- [x] Host the app online ([live app](https://naod-shift-scheduler.streamlit.app))

## Tech

`Python` `Google OR-Tools` `CP-SAT` `constraint programming` `optimization` `Streamlit` `pandas` `matplotlib` `pytest`
