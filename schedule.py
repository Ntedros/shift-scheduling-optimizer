"""Make a 24/7 schedule and compare it with a coordinator-style schedule.

Usage:
    python schedule.py                       # uses config.json and staff.json
    python schedule.py --time-limit 60
    python schedule.py --config my_home.json --staff my_staff.json

Writes:
    schedule.csv        who works each shift
    staff_summary.csv   hours, overtime and cost per person
    roster.png          colour-coded roster chart
    comparison.md       optimizer vs coordinator-style schedule
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.colors import ListedColormap

from baseline import greedy_schedule
from optimizer import solve
from roster import ROOT, Problem, evaluate, load_problem

SHIFT_COLORS = {"": "#f4f6f7", "D": "#f6c85f", "E": "#6f4e7c", "N": "#0b3954"}


def write_schedule(problem: Problem, schedule: dict, path: Path) -> None:
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "weekday", "shift", "staff_needed", "staff"])
        for slot in problem.slots:
            w.writerow(
                [
                    slot.date,
                    slot.date.strftime("%a"),
                    slot.code,
                    slot.needed,
                    "; ".join(schedule[slot.index]),
                ]
            )


def write_summary(result: dict, path: Path) -> None:
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "staff",
                "type",
                "hours_by_week",
                "overtime_hours",
                "disliked_shifts",
                "quick_returns",
                "cost",
            ]
        )
        for name, s in result["staff"].items():
            w.writerow(
                [
                    name,
                    s["type"],
                    " / ".join(map(str, s["hours_by_week"])),
                    s["overtime_hours"],
                    s["disliked_shifts"],
                    s["quick_returns"],
                    f"{s['cost']:.2f}",
                ]
            )


def plot_roster(problem: Problem, schedule: dict, path: Path) -> None:
    fig = roster_figure(problem, schedule)
    fig.savefig(path, dpi=150)
    plt.close(fig)


def roster_figure(problem: Problem, schedule: dict):
    """Colour-coded roster chart (returns a matplotlib figure)."""
    names = [s.name for s in problem.staff]
    codes = list(SHIFT_COLORS)
    grid = [[0] * problem.days for _ in names]
    labels = [[""] * problem.days for _ in names]
    for slot in problem.slots:
        for n in schedule[slot.index]:
            r = names.index(n)
            grid[r][slot.day] = codes.index(slot.code)
            labels[r][slot.day] = slot.code
    fig, ax = plt.subplots(figsize=(11, 0.42 * len(names) + 1.6))
    ax.imshow(
        grid,
        cmap=ListedColormap(list(SHIFT_COLORS.values())),
        vmin=0,
        vmax=len(codes) - 1,
        aspect="auto",
    )
    for r, row in enumerate(labels):
        for c, code in enumerate(row):
            if code:
                ax.text(
                    c,
                    r,
                    code,
                    ha="center",
                    va="center",
                    fontsize=8,
                    color="black" if code == "D" else "white",
                )
    dates = [
        problem.slots[d * problem.shifts_per_day].date for d in range(problem.days)
    ]
    for r, s in enumerate(problem.staff):
        for c, d in enumerate(dates):
            if d.isoformat() in s.days_off:
                ax.text(
                    c,
                    r,
                    "off",
                    ha="center",
                    va="center",
                    fontsize=7,
                    color="#95a5a6",
                    style="italic",
                )
    ax.set_xticks(
        range(problem.days), [d.strftime("%a\n%b %d") for d in dates], fontsize=7
    )
    types = {s.name: s.type.replace("_", "-") for s in problem.staff}
    ax.set_yticks(range(len(names)), [f"{n} ({types[n]})" for n in names], fontsize=8)
    ax.set_xticks([x - 0.5 for x in range(1, problem.days)], minor=True)
    ax.set_yticks([y - 0.5 for y in range(1, len(names))], minor=True)
    ax.grid(which="minor", color="white", lw=1.5)
    ax.tick_params(which="both", length=0)
    for week in range(1, problem.config["weeks"]):
        ax.axvline(week * 7 - 0.5, color="#c0392b", lw=1.5)
    shift_names = ", ".join(
        f"{s['code']} = {s['name']} {s['start']}" for s in problem.config["shifts"]
    )
    ax.set_title(f"Optimized roster: {shift_names}", fontsize=10)
    fig.tight_layout()
    return fig


def comparison_table(opt: dict, base: dict, solve_info: dict) -> str:
    def row(label, a, b, money=False):
        fmt = (lambda v: f"${v:,.0f}") if money else str
        return f"| {label} | {fmt(b)} | {fmt(a)} |"

    saving = base["total_cost"] - opt["total_cost"]
    lines = [
        "| | Coordinator-style schedule | Optimizer |",
        "|---|---|---|",
        row("Labour cost", opt["total_cost"], base["total_cost"], money=True),
        row("Overtime hours", opt["overtime_hours"], base["overtime_hours"]),
        row(
            "Unused guaranteed hours",
            opt["unused_guaranteed_hours"],
            base["unused_guaranteed_hours"],
        ),
        row("Rule problems", len(opt["violations"]), len(base["violations"])),
        row("Disliked shifts", opt["disliked_shifts"], base["disliked_shifts"]),
        row(
            "Quick returns (8 h between shifts)",
            opt["quick_returns"],
            base["quick_returns"],
        ),
        "",
        (
            f"Saving: ${saving:,.0f} ({100 * saving / base['total_cost']:.1f}%) for this period. "
            f"Solver status: {solve_info['status']} in {solve_info['seconds']} s."
        ),
    ]
    if base["violations"]:
        lines += ["", "Rule problems in the coordinator-style schedule:"] + [
            f"- {v}" for v in base["violations"]
        ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--config", default=ROOT / "config.json", type=Path)
    ap.add_argument("--staff", default=ROOT / "staff.json", type=Path)
    ap.add_argument("--time-limit", default=30.0, type=float)
    ap.add_argument("--out", default=ROOT, type=Path)
    args = ap.parse_args()

    problem = load_problem(args.config, args.staff)
    solved = solve(problem, time_limit=args.time_limit)
    opt = evaluate(problem, solved["schedule"])
    base = evaluate(problem, greedy_schedule(problem))

    args.out.mkdir(parents=True, exist_ok=True)
    write_schedule(problem, solved["schedule"], args.out / "schedule.csv")
    write_summary(opt, args.out / "staff_summary.csv")
    plot_roster(problem, solved["schedule"], args.out / "roster.png")
    table = comparison_table(opt, base, solved)
    (args.out / "comparison.md").write_text(table + "\n")
    print(table)
    return 0 if opt["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
