"""Command line: build a schedule, compare it with a coordinator-style one, save the results.

python schedule.py                       # uses config.json and staff.json
python schedule.py --time-limit 20 --out results
"""

from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.colors import ListedColormap  # noqa: E402

from actions import schedule_rows, summary_table, to_excel  # noqa: E402
from baseline import greedy_schedule  # noqa: E402
from optimizer import solve  # noqa: E402
from roster import ROOT, assignments_by_person, evaluate, load_problem  # noqa: E402

COLORS = ["#f4f4f4", "#9ecae1", "#fdae6b", "#6a51a3", "#74c476", "#fd8d3c", "#e377c2"]


def roster_figure(problem, schedule):
    """Heatmap: people down the side, days across, colour by shift type."""
    codes = sorted(
        {s.code for s in problem.slots}, key=lambda c: min(s.start % 96 for s in problem.slots if s.code == c)
    )
    code_ix = {c: i + 1 for i, c in enumerate(codes)}
    people = [p.name for p in problem.staff]
    worked = assignments_by_person(problem, schedule)
    grid = [[0] * len(problem.dates) for _ in people]
    text = [[""] * len(problem.dates) for _ in people]
    many = len(problem.homes) > 1
    for r, p in enumerate(problem.staff):
        for d in p.days_off:
            if d in problem.dates:
                text[r][problem.dates.index(d)] = "off"
        for s in worked[p.name]:
            grid[r][s.day] = code_ix[s.code]
            text[r][s.day] = (s.home[0] if many else "") + s.code
    fig, ax = plt.subplots(figsize=(max(8, len(problem.dates) * 0.55), max(4, len(people) * 0.35)))
    cmap = ListedColormap(COLORS[: len(codes) + 1])
    ax.imshow(grid, cmap=cmap, vmin=0, vmax=len(codes), aspect="auto")
    for r in range(len(people)):
        for c in range(len(problem.dates)):
            if text[r][c]:
                ax.text(c, r, text[r][c], ha="center", va="center", fontsize=7)
    ax.set_yticks(range(len(people)), people, fontsize=8)
    labels = [d[5:] + ("*" if d in problem.holidays else "") for d in problem.dates]
    ax.set_xticks(range(len(problem.dates)), labels, rotation=90, fontsize=7)
    names = {}
    for s in problem.slots:
        names.setdefault(s.code, s.name)
    ax.set_title(
        "Roster  ·  " + "  ·  ".join(f"{c} = {names[c]}" for c in codes) + "  ·  * stat holiday", fontsize=9
    )
    fig.tight_layout()
    return fig


def comparison_table(opt: dict, base: dict, info: dict) -> str:
    rows = [
        ("Total cost", f"${base['total_cost']:,.0f}", f"${opt['total_cost']:,.0f}"),
        ("Overtime hours", f"{base['overtime_hours']:g}", f"{opt['overtime_hours']:g}"),
        ("Stat holiday premium", f"${base['holiday_cost']:,.0f}", f"${opt['holiday_cost']:,.0f}"),
        ("Rule problems", str(len(base["violations"])), str(len(opt["violations"]))),
        ("Disliked shifts", str(base["disliked_shifts"]), str(opt["disliked_shifts"])),
        ("Day-off requests broken", str(base["requests_broken"]), str(opt["requests_broken"])),
        ("Quick returns", str(base["quick_returns"]), str(opt["quick_returns"])),
    ]
    out = ["| | Coordinator-style | Optimizer |", "|---|---:|---:|"]
    out += [f"| {a} | {b} | {c} |" for a, b, c in rows]
    saving = base["total_cost"] - opt["total_cost"]
    out.append("")
    out.append(
        f"Saving: ${saving:,.0f} ({saving / base['total_cost']:.1%}). "
        f"Solver status {info['status']} in {info['seconds']:.1f}s."
    )
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=ROOT / "config.json")
    ap.add_argument("--staff", default=ROOT / "staff.json")
    ap.add_argument("--time-limit", type=float, default=20)
    ap.add_argument("--out", default=ROOT)
    args = ap.parse_args()

    problem = load_problem(args.config, args.staff)
    info = solve(problem, time_limit=args.time_limit)
    opt = evaluate(problem, info["schedule"])
    base = evaluate(problem, greedy_schedule(problem))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    schedule_rows(problem, info["schedule"]).to_csv(out / "schedule.csv", index=False)
    summary_table(opt).to_csv(out / "staff_summary.csv", index=False)
    (out / "schedule.xlsx").write_bytes(to_excel(problem, info["schedule"]))
    roster_figure(problem, info["schedule"]).savefig(out / "roster.png", dpi=150)
    table = comparison_table(opt, base, info)
    (out / "comparison.md").write_text(table + "\n")
    print(table)


if __name__ == "__main__":
    main()
