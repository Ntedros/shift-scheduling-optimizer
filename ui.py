"""Look and feel: theme CSS, the app header, and the weekly schedule board."""

from __future__ import annotations

import html
from datetime import date

from roster import QH, Problem, assignments_by_person, fmt_time

CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
html, body, [class*="css"], .stApp, button, input, textarea, select { font-family: 'Inter', sans-serif; }
.stApp { background: #f6f7fb; }
header[data-testid="stHeader"] { background: transparent; }
.block-container { padding-top: 1.2rem; max-width: 1500px; }
section[data-testid="stSidebar"] { background: #ffffff; border-right: 1px solid #e6e8ef; }
section[data-testid="stSidebar"] h2 { font-size: 0.78rem; text-transform: uppercase; letter-spacing: .06em; color: #6b7280; }
div[data-testid="stMetric"] { background: #fff; border: 1px solid #e6e8ef; border-radius: 12px; padding: 12px 14px; }
div[data-testid="stMetricLabel"] p { color: #6b7280; font-size: .8rem; }
div[data-testid="stMetricValue"] { font-size: 1.5rem; font-weight: 700; color: #111827; }
.stTabs [data-baseweb="tab-list"] { gap: 4px; background: #fff; border: 1px solid #e6e8ef; border-radius: 12px; padding: 4px; }
.stTabs [data-baseweb="tab"] { height: 38px; padding: 0 14px; border-radius: 8px; font-weight: 500; }
.stTabs [aria-selected="true"] { background: #eef2ff; color: #3730a3 !important; }
.stTabs [data-baseweb="tab-highlight"], .stTabs [data-baseweb="tab-border"] { display: none; }
.stButton button, .stDownloadButton button { border-radius: 8px; font-weight: 600; }
div[data-testid="stExpander"] { background: #fff; border-radius: 10px; }

.topbar { display:flex; align-items:center; justify-content:space-between; background:#fff; border:1px solid #e6e8ef;
  border-radius:14px; padding:14px 18px; margin-bottom:14px; }
.brand { display:flex; align-items:center; gap:12px; }
.logo { width:40px; height:40px; border-radius:10px; background:linear-gradient(135deg,#4f46e5,#7c3aed); color:#fff;
  display:flex; align-items:center; justify-content:center; font-weight:700; font-size:.8rem; }
.brand h1 { font-size:1.15rem; margin:0; padding:0; color:#111827; font-weight:700; }
.brand p { margin:0; color:#6b7280; font-size:.82rem; }
.pill { display:inline-flex; align-items:center; gap:6px; padding:5px 10px; border-radius:999px; font-size:.78rem; font-weight:600; }
.pill.ok { background:#ecfdf5; color:#047857; } .pill.warning { background:#fffbeb; color:#b45309; }
.pill.critical { background:#fef2f2; color:#b91c1c; } .pill.muted { background:#f3f4f6; color:#4b5563; }
.topright { display:flex; gap:8px; flex-wrap:wrap; justify-content:flex-end; }

.board-wrap { background:#fff; border:1px solid #e6e8ef; border-radius:14px; overflow-x:auto; }
table.board { border-collapse:separate; border-spacing:0; width:100%; min-width:980px; font-size:.8rem; }
table.board th, table.board td { border-bottom:1px solid #eef0f4; border-right:1px solid #f1f2f6; padding:6px; vertical-align:top; }
table.board th { background:#fafbfd; position:sticky; top:0; z-index:1; text-align:left; font-weight:600; color:#374151; }
table.board th.day { min-width:118px; }
table.board th .dnum { font-size:1.05rem; font-weight:700; color:#111827; }
table.board th .dname { color:#6b7280; font-weight:500; font-size:.72rem; text-transform:uppercase; letter-spacing:.04em; }
table.board th.weekend, table.board td.weekend { background:#fbfbfe; }
table.board th.holiday { background:#fff7ed; }
.hol { display:inline-block; margin-top:3px; font-size:.68rem; color:#c2410c; font-weight:600; }
td.person { min-width:190px; position:sticky; left:0; background:#fff; z-index:1; }
.who { display:flex; gap:9px; align-items:center; }
.avatar { width:30px; height:30px; border-radius:50%; color:#fff; display:flex; align-items:center; justify-content:center;
  font-weight:700; font-size:.72rem; flex-shrink:0; }
.who .nm { font-weight:600; color:#111827; }
.who .meta { color:#6b7280; font-size:.7rem; }
.bar { height:4px; background:#eef0f4; border-radius:4px; margin-top:4px; width:110px; }
.bar > span { display:block; height:4px; border-radius:4px; }
.chip { border-radius:7px; padding:4px 7px; margin-bottom:4px; border-left:3px solid; line-height:1.25; }
.chip b { font-weight:600; } .chip .t { font-size:.7rem; opacity:.85; white-space:nowrap; }
.chip.day { background:#eff6ff; border-color:#3b82f6; color:#1e3a8a; }
.chip.mid { background:#f0fdfa; border-color:#14b8a6; color:#134e4a; }
.chip.eve { background:#fffbeb; border-color:#f59e0b; color:#78350f; }
.chip.night { background:#f5f3ff; border-color:#7c3aed; color:#3b0764; }
.chip.leave { background:#f3f4f6; border-color:#9ca3af; color:#4b5563; }
.chip.ask { background:transparent; border:1px dashed #d1d5db; color:#9ca3af; }
.chip.open { background:#fef2f2; border-color:#ef4444; color:#991b1b; }
.chip.bad { box-shadow: inset 0 0 0 1px #ef4444; }
tr.openrow td { background:#fffafa; }
tr.totals td { background:#fafbfd; font-size:.72rem; color:#4b5563; }
.ok { color:#047857; font-weight:600; } .short { color:#b91c1c; font-weight:600; }
.legend { display:flex; gap:14px; flex-wrap:wrap; margin:10px 2px 0; font-size:.74rem; color:#4b5563; }
.legend span i { display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:5px; vertical-align:-1px; }
section[data-testid="stSidebar"] div[data-testid="stMetricValue"] { font-size:1.15rem; }
section[data-testid="stSidebar"] div[data-testid="stMetric"] { padding:8px 10px; }
.empty { text-align:center; padding:60px 20px; background:#fff; border:1px dashed #d1d5db; border-radius:14px; color:#4b5563; }
.empty h3 { color:#111827; margin-bottom:6px; }
</style>
"""

AVATAR_COLORS = ["#4f46e5", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#ec4899", "#14b8a6", "#64748b"]


def shift_kind(start_qh: int) -> str:
    h = (start_qh % (24 * QH)) / QH
    if 5 <= h < 10:
        return "day"
    if 10 <= h < 14:
        return "mid"
    if 14 <= h < 19:
        return "eve"
    return "night"


def initials(name: str) -> str:
    parts = name.split()
    return (parts[0][0] + (parts[1][0] if len(parts) > 1 else parts[0][1:2])).upper()


def avatar_color(name: str) -> str:
    return AVATAR_COLORS[sum(map(ord, name)) % len(AVATAR_COLORS)]


def topbar(title: str, subtitle: str, pills: list[tuple[str, str]]) -> str:
    right = "".join(f'<span class="pill {cls}">{html.escape(text)}</span>' for text, cls in pills)
    return (
        f'<div class="topbar"><div class="brand"><div class="logo">24/7</div><div>'
        f"<h1>{html.escape(title)}</h1><p>{html.escape(subtitle)}</p></div></div>"
        f'<div class="topright">{right}</div></div>'
    )


def board_html(
    problem: Problem,
    schedule: dict,
    result: dict,
    week: int,
    homes: list[str],
    locks: dict | None = None,
    people: list[str] | None = None,
) -> str:
    """A week board: people down the side, days across, a coloured chip for each shift."""
    locks = locks or {}
    days = list(range(week * 7, min(week * 7 + 7, len(problem.dates))))
    many = len(problem.homes) > 1
    slots = [s for s in problem.slots if s.day in days and s.home in homes]
    worked = assignments_by_person(problem, schedule)
    flagged = {}
    for v in result["violations"]:
        who = v.split(":")[0].split(" on ")[0].strip()
        flagged.setdefault(who, set()).update(d for d in problem.dates if d in v)

    # header
    head = ["<th>Team member</th>"]
    for d in days:
        iso = problem.dates[d]
        dt = date.fromisoformat(iso)
        cls = "day" + (" weekend" if dt.weekday() >= 5 else "") + (" holiday" if iso in problem.holidays else "")
        hol = f'<div class="hol">★ {html.escape(problem.holidays[iso])}</div>' if iso in problem.holidays else ""
        head.append(
            f'<th class="{cls}"><div class="dname">{dt:%a}</div><div class="dnum">{dt:%b} {dt.day}</div>{hol}</th>'
        )
    rows = ["<tr>" + "".join(head) + "</tr>"]

    # open shifts
    open_cells, any_open = [], False
    for d in days:
        chips = []
        for s in slots:
            if s.day != d:
                continue
            gap = s.needed - len(schedule.get(s.id, []))
            if gap > 0:
                any_open = True
                tag = f"{s.home.split()[0]} · " if many else ""
                chips.append(
                    f'<div class="chip open"><b>{gap} open</b> · {html.escape(s.name)}'
                    f'<div class="t">{tag}{fmt_time(s.start)}–{fmt_time(s.end)}</div></div>'
                )
        wk = " weekend" if date.fromisoformat(problem.dates[d]).weekday() >= 5 else ""
        open_cells.append(f'<td class="{wk.strip()}">{"".join(chips)}</td>')
    if any_open:
        rows.append(
            '<tr class="openrow"><td class="person"><div class="who"><div class="avatar" style="background:#ef4444">!'
            '</div><div><div class="nm">Open shifts</div><div class="meta">Need someone</div></div></div></td>'
            + "".join(open_cells)
            + "</tr>"
        )

    # people
    weekly_cap = problem.rules["standard_weekly_hours"]
    for p in problem.staff:
        if people is not None and p.name not in people:
            continue
        mine = [s for s in worked[p.name] if s.day in days and s.home in homes]
        if not mine and not p.can_work_home_any(homes):
            continue
        info = result["staff"][p.name]
        hrs = info["hours_by_week"][week] if week < len(info["hours_by_week"]) else 0
        target = p.max_weekly_hours or (
            problem.rules["full_time_guaranteed_hours"] if p.type == "full_time" else weekly_cap
        )
        pct = min(100, hrs / target * 100) if target else 0
        color = (
            "#ef4444" if hrs > weekly_cap else ("#10b981" if p.type != "full_time" or hrs >= target else "#f59e0b")
        )
        kind = p.type.replace("_", "-")
        cert = " · certified" if p.certified else ""
        cells = []
        for d in days:
            iso = problem.dates[d]
            chips = []
            for s in mine:
                if s.day != d:
                    continue
                lock = " 🔒" if locks.get((s.id, p.name)) == 1 else ""
                star = " ★" if s.holiday else ""
                bad = " bad" if iso in flagged.get(p.name, set()) else ""
                where = f"{s.home.split()[0]} · " if many else ""
                place = f'<div class="t">{html.escape(where.rstrip(" ·"))}</div>' if where else ""
                chips.append(
                    f'<div class="chip {shift_kind(s.start)}{bad}"><b>{html.escape(s.name)}</b>{lock}{star}'
                    f'<div class="t">{fmt_time(s.start)}–{fmt_time(s.end)}</div>{place}</div>'
                )
            if not chips and iso in p.days_off:
                chips.append('<div class="chip leave"><b>Leave</b><div class="t">Approved</div></div>')
            elif not chips and iso in p.requests_off:
                chips.append('<div class="chip ask"><div class="t">Asked off</div></div>')
            wk = "weekend" if date.fromisoformat(iso).weekday() >= 5 else ""
            cells.append(f'<td class="{wk}">{"".join(chips)}</td>')
        rows.append(
            '<tr><td class="person"><div class="who">'
            f'<div class="avatar" style="background:{avatar_color(p.name)}">{initials(p.name)}</div>'
            f'<div><div class="nm">{html.escape(p.name)}</div>'
            f'<div class="meta">{kind}{cert} · {hrs:g}h / {target:g}h</div>'
            f'<div class="bar"><span style="width:{pct:.0f}%;background:{color}"></span></div></div></div></td>'
            + "".join(cells)
            + "</tr>"
        )

    # totals
    tot = ['<td class="person"><div class="nm" style="font-weight:600">Day totals</div></td>']
    for d in days:
        ds = [s for s in slots if s.day == d]
        need = sum(s.needed for s in ds)
        have = sum(min(len(schedule.get(s.id, [])), s.needed) for s in ds)
        hours = sum(s.hours * len(schedule.get(s.id, [])) for s in ds)
        cls = "ok" if have >= need else "short"
        tot.append(f'<td><span class="{cls}">{have}/{need} filled</span><br>{hours:g} staff hours</td>')
    rows.append('<tr class="totals">' + "".join(tot) + "</tr>")

    legend = (
        '<div class="legend">'
        '<span><i style="background:#3b82f6"></i>Day</span><span><i style="background:#14b8a6"></i>Mid</span>'
        '<span><i style="background:#f59e0b"></i>Evening</span><span><i style="background:#7c3aed"></i>Night</span>'
        '<span><i style="background:#9ca3af"></i>Leave</span><span><i style="background:#ef4444"></i>Open or rule problem</span>'
        "<span>★ stat holiday (1.5x)</span><span>🔒 locked</span></div>"
    )
    return f'<div class="board-wrap"><table class="board">{"".join(rows)}</table></div>{legend}'


def empty_state() -> str:
    return (
        '<div class="empty"><h3>No schedule yet</h3>'
        "<p>Check your homes and shifts in <b>Setup</b> and your people in <b>Team</b>, "
        "then press <b>Build schedule</b>.</p></div>"
    )
