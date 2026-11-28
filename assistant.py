"""'Ask the scheduler': a Claude assistant that can read the live schedule and suggest changes.

Safety and cost rules:
- The API key is read by the app from Streamlit secrets or an environment variable. It is never stored here.
- The assistant can only read the schedule and *suggest* changes. A person must press Apply.
- Every tool input is checked (names, dates, homes, shifts). Bad input comes back as an error the model can fix.
- The tool loop stops after MAX_STEPS rounds, and tool results are trimmed so a reply can't get huge.
"""

from __future__ import annotations

import json
from datetime import date

from actions import move, rank_cover
from alerts import build_alerts, coverage
from roster import Problem, evaluate, fmt_time

DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_STEPS = 6
MAX_RESULT_CHARS = 6000
MAX_QUESTION_CHARS = 600
HISTORY_TURNS = 8


class ToolError(ValueError):
    """Bad tool input. The message goes back to the model so it can try again."""


TOOLS = [
    {
        "name": "get_overview",
        "description": "Totals for the whole schedule: cost, overtime, coverage, homes, shifts and the top alerts.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_person",
        "description": (
            "One staff member's shifts, hours per week, overtime, approved leave, "
            "day-off requests and shift preferences."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Staff name"}},
            "required": ["name"],
        },
    },
    {
        "name": "get_day",
        "description": "Who works each shift on a date. Optionally for one home.",
        "input_schema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "home": {"type": "string"},
            },
            "required": ["date"],
        },
    },
    {
        "name": "find_cover",
        "description": "Rank everyone who could take a shift, cheapest and rule-safe first. "
        "Use 'remove' when replacing someone (for example a sick call).",
        "input_schema": {
            "type": "object",
            "properties": {
                "home": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "shift": {"type": "string", "description": "Shift code like D, E, N"},
                "remove": {"type": "string", "description": "Person coming off the shift (optional)"},
            },
            "required": ["home", "date", "shift"],
        },
    },
    {
        "name": "check_change",
        "description": "Test changes without saving them. Returns the cost change and any new rule problems.",
        "input_schema": {"$ref": "#/$defs/changes"},
    },
    {
        "name": "propose_change",
        "description": "Suggest changes to the coordinator. They see the changes and must press Apply. "
        "Always check_change first. Only one proposal is kept; a new one replaces the old one.",
        "input_schema": {"$ref": "#/$defs/changes"},
    },
]

CHANGES_SCHEMA = {
    "type": "object",
    "properties": {
        "changes": {
            "type": "array",
            "maxItems": 12,
            "items": {
                "type": "object",
                "properties": {
                    "home": {"type": "string"},
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                    "shift": {"type": "string"},
                    "remove": {"type": "string", "description": "Name to take off (optional)"},
                    "add": {"type": "string", "description": "Name to put on (optional)"},
                },
                "required": ["home", "date", "shift"],
            },
        },
        "reason": {"type": "string", "description": "One plain sentence the coordinator will read"},
    },
    "required": ["changes"],
}
for _t in TOOLS:
    if _t["input_schema"].get("$ref"):
        _t["input_schema"] = CHANGES_SCHEMA


def _trim(obj, limit: int = MAX_RESULT_CHARS) -> str:
    text = json.dumps(obj, default=str, separators=(",", ":"))
    if len(text) > limit:
        text = text[: limit - 40] + '..."(trimmed)"'
    return text


class ScheduleTools:
    """Runs the assistant's tools against one schedule. Never changes that schedule."""

    def __init__(self, problem: Problem, schedule: dict, max_chars: int = MAX_RESULT_CHARS):
        self.max_chars = max_chars
        self.problem = problem
        self.schedule = schedule
        self.result = evaluate(problem, schedule)
        self.staged: dict | None = None

    # ------------------------------------------------------------ input checks
    def name(self, value) -> str:
        text = str(value or "").strip()
        if not text:
            raise ToolError("A staff name is needed")
        names = [p.name for p in self.problem.staff]
        exact = [n for n in names if n.lower() == text.lower()]
        if exact:
            return exact[0]
        starts = [n for n in names if n.lower().startswith(text.lower())]
        if len(starts) == 1:
            return starts[0]
        raise ToolError(f"No staff member called '{text}'. Staff: {', '.join(names)}")

    def date(self, value) -> str:
        try:
            iso = date.fromisoformat(str(value).strip()).isoformat()
        except ValueError:
            raise ToolError(f"'{value}' isn't a date. Use YYYY-MM-DD.") from None
        if iso not in self.problem.dates:
            raise ToolError(
                f"{iso} is outside this schedule ({self.problem.dates[0]} to {self.problem.dates[-1]})"
            )
        return iso

    def home(self, value) -> str:
        text = str(value or "").strip().lower()
        homes = self.problem.homes
        match = (
            [h for h in homes if h.lower() == text] or [h for h in homes if h.lower().startswith(text)]
            if text
            else []
        )
        if len(match) == 1:
            return match[0]
        if not text and len(homes) == 1:
            return homes[0]
        raise ToolError(f"No home called '{value}'. Homes: {', '.join(homes)}")

    def slot_id(self, home, day, shift) -> str:
        h, d = self.home(home), self.date(day)
        code = str(shift or "").strip()
        conf = next(x for x in self.problem.config["homes"] if x["name"] == h)
        codes = {s["code"].lower(): s["code"] for s in conf["shifts"]}
        names = {str(s.get("name", "")).lower(): s["code"] for s in conf["shifts"]}
        code = codes.get(code.lower()) or names.get(code.lower())
        if not code:
            raise ToolError(f"{h} has no shift '{shift}'. Shifts: {', '.join(codes.values())}")
        sid = f"{h}|{d}|{code}"
        if sid not in self.problem.slot_by_id():
            raise ToolError(f"{h} doesn't run the {code} shift on {d}")
        return sid

    # ------------------------------------------------------------ tools
    def get_overview(self) -> dict:
        r = self.result
        alerts = build_alerts(self.problem, self.schedule, r)
        return {
            "period": f"{self.problem.dates[0]} to {self.problem.dates[-1]}",
            "labour_cost": round(r["total_cost"], 2),
            "overtime_hours": r["overtime_hours"],
            "stat_holiday_premium": round(r["holiday_cost"], 2),
            "coverage": f"{coverage(self.problem, self.schedule):.0%}",
            "rule_problems": len(r["violations"]),
            "stat_holidays": self.problem.holidays,
            "homes": {
                h["name"]: [
                    f"{s['code']} = {s.get('name', s['code'])} {s['start']} for {s['hours']}h" for s in h["shifts"]
                ]
                for h in self.problem.config["homes"]
            },
            "alerts": [f"{a['level']}: {a['message']}" for a in alerts if a["level"] != "info"][:15],
        }

    def get_person(self, name) -> dict:
        n = self.name(name)
        p = self.problem.staff_by_name()[n]
        s = self.result["staff"][n]
        shifts = [
            f"{x.date} {x.home} {x.code} {x.name} {fmt_time(x.start)}-{fmt_time(x.end)}"
            for x in sorted(
                (
                    self.problem.slot_by_id()[sid]
                    for sid, ns in self.schedule.items()
                    if n in ns and sid in self.problem.slot_by_id()
                ),
                key=lambda x: x.start,
            )
        ]
        return {
            "name": n,
            "type": p.type,
            "wage": p.wage,
            "certified": p.certified,
            "homes": p.homes or "any",
            "cannot_work": p.no_shifts,
            "dislikes": p.dislikes,
            "prefers": p.prefers,
            "approved_leave": p.days_off,
            "day_off_requests": p.requests_off,
            "min_weekly_hours": p.min_weekly_hours,
            "max_weekly_hours": p.max_weekly_hours,
            "hours_by_week": s["hours_by_week"],
            "overtime_hours": s["overtime_hours"],
            "weekend_shifts": s["weekend_shifts"],
            "night_shifts": s["night_shifts"],
            "shifts": shifts[:40],
        }

    def get_day(self, date, home=None) -> dict:
        d = self.date(date)
        homes = [self.home(home)] if home else self.problem.homes
        out = {}
        for s in self.problem.slots:
            if s.date == d and s.home in homes:
                out[f"{s.home} {s.code} {s.name} {fmt_time(s.start)}-{fmt_time(s.end)}"] = {
                    "staff": self.schedule.get(s.id, []),
                    "needed": s.needed,
                    "certified_needed": s.certified_needed,
                }
        return {"date": d, "stat_holiday": self.problem.holidays.get(d), "shifts": out}

    def find_cover(self, home, date, shift, remove=None) -> dict:
        sid = self.slot_id(home, date, shift)
        out_name = self.name(remove) if remove else None
        if out_name and out_name not in self.schedule.get(sid, []):
            raise ToolError(f"{out_name} isn't on that shift")
        table = rank_cover(self.problem, self.schedule, sid, out_name)
        return {"shift": sid, "removing": out_name, "candidates": table.head(8).to_dict("records")}

    def _apply(self, changes) -> tuple[dict, list[dict]]:
        if not isinstance(changes, list) or not changes:
            raise ToolError("Give at least one change")
        if len(changes) > 12:
            raise ToolError("At most 12 changes at a time")
        new, clean = self.schedule, []
        for c in changes:
            if not isinstance(c, dict):
                raise ToolError("Each change needs home, date, shift and remove and/or add")
            sid = self.slot_id(c.get("home"), c.get("date"), c.get("shift"))
            out_name = self.name(c["remove"]) if c.get("remove") else None
            in_name = self.name(c["add"]) if c.get("add") else None
            if not out_name and not in_name:
                raise ToolError("Each change needs 'remove', 'add' or both")
            if out_name and out_name not in new.get(sid, []):
                raise ToolError(f"{out_name} isn't on {sid.replace('|', ' ')}")
            if in_name and in_name in new.get(sid, []):
                raise ToolError(f"{in_name} is already on {sid.replace('|', ' ')}")
            new = move(new, sid, out_name, in_name)
            clean.append({"shift": sid.replace("|", " "), "remove": out_name, "add": in_name})
        return new, clean

    def check_change(self, changes, reason=None) -> dict:
        new, clean = self._apply(changes)
        after = evaluate(self.problem, new)
        before_v = set(self.result["violations"])
        return {
            "changes": clean,
            "cost_change": round(after["total_cost"] - self.result["total_cost"], 2),
            "overtime_change": after["overtime_hours"] - self.result["overtime_hours"],
            "new_rule_problems": [v for v in after["violations"] if v not in before_v][:10],
            "fixed_rule_problems": [v for v in self.result["violations"] if v not in set(after["violations"])][
                :10
            ],
        }

    def propose_change(self, changes, reason=None) -> dict:
        check = self.check_change(changes)
        new, clean = self._apply(changes)
        self.staged = {"schedule": new, "changes": clean, "reason": str(reason or "")[:300], **check}
        return {"status": "shown to the coordinator, waiting for them to press Apply", **check}

    def run(self, name: str, args: dict) -> tuple[str, bool]:
        """Run one tool. Returns (result text, is_error)."""
        fn = {
            "get_overview": self.get_overview,
            "get_person": self.get_person,
            "get_day": self.get_day,
            "find_cover": self.find_cover,
            "check_change": self.check_change,
            "propose_change": self.propose_change,
        }.get(name)
        if fn is None:
            return f"Unknown tool '{name}'", True
        try:
            return _trim(fn(**(args or {})), self.max_chars), False
        except ToolError as exc:
            return str(exc), True
        except TypeError:
            return f"Wrong inputs for {name}", True


def system_prompt(problem: Problem) -> str:
    homes = "; ".join(
        f"{h['name']}: "
        + ", ".join(f"{s['code']}={s.get('name', s['code'])} {s['start']} {s['hours']}h" for s in h["shifts"])
        for h in problem.config["homes"]
    )
    return (
        "You help a coordinator run a 24/7 staff schedule for group homes in Manitoba. "
        f"The schedule runs {problem.dates[0]} to {problem.dates[-1]}. Homes and shifts: {homes}. "
        f"Staff: {', '.join(p.name for p in problem.staff)}. "
        "Rules: overtime after 8h a day and 40h a week at 1.5x (unless averaging), 36h weekly rest, "
        "stat holidays pay 1.5x for hours worked, approved leave can't be scheduled, certified staff needed on most shifts.\n"
        "Always look things up with the tools. Never guess names, dates or numbers. "
        "You can't change the schedule yourself: to suggest a change, run check_change, then propose_change. "
        "Tell the coordinator to press Apply if they agree. Never say a change was made.\n"
        "Write in plain language with short sentences. No em dashes. Keep answers under 150 words. "
        "Use dollar amounts and names. If something breaks a rule, say so clearly."
    )


def clean_history(history: list[dict], turns: int) -> list[dict]:
    """Keep only recent plain user/assistant text, starting with a user turn."""
    msgs = [m for m in history[-turns * 2 :] if m.get("role") in ("user", "assistant")]
    msgs = [
        {"role": m["role"], "content": str(m["content"])[:2000]}
        for m in msgs
        if not str(m["content"]).startswith("⚠️")
    ]
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    return msgs


class ClaudeProvider:
    """Claude through the Anthropic SDK (paid)."""

    label = "Claude"

    def __init__(self, client, model: str = DEFAULT_MODEL):
        self.client, self.model = client, model

    def ask(self, problem, schedule, history, question) -> dict:
        try:
            return ask(self.client, self.model, problem, schedule, history, question)
        except Exception as exc:  # noqa: BLE001 - turned into a plain message
            raise AIError(friendly_error(exc)) from None


class AIError(RuntimeError):
    """An AI failure with a message that's safe to show (never contains the key)."""


def _blocks_to_dicts(content) -> list[dict]:
    out = []
    for b in content:
        if b.type == "text":
            out.append({"type": "text", "text": b.text})
        elif b.type == "tool_use":
            out.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
    return out


def ask(client, model: str, problem: Problem, schedule: dict, history: list[dict], question: str) -> dict:
    """Answer one question. Returns {'reply', 'staged', 'tools_used'}. Raises the client's errors."""
    question = (question or "").strip()[:MAX_QUESTION_CHARS]
    if not question:
        return {"reply": "Ask me something about the schedule.", "staged": None, "tools_used": []}
    tools = ScheduleTools(problem, schedule)
    messages = clean_history(history, HISTORY_TURNS) + [{"role": "user", "content": question}]
    used, reply = [], ""
    for _ in range(MAX_STEPS):
        resp = client.messages.create(
            model=model, max_tokens=1200, system=system_prompt(problem), tools=TOOLS, messages=messages
        )
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        calls = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not calls:
            reply = text
            break
        messages.append({"role": "assistant", "content": _blocks_to_dicts(resp.content)})
        results = []
        for call in calls:
            out, err = tools.run(call.name, call.input if isinstance(call.input, dict) else {})
            used.append(call.name)
            results.append({"type": "tool_result", "tool_use_id": call.id, "content": out, "is_error": err})
        messages.append({"role": "user", "content": results})
    else:
        reply = (
            text + "\n\n" if text else ""
        ) + "I stopped there to keep things quick. Ask me a narrower question."
    if not reply:
        reply = "I couldn't put an answer together. Try asking another way."
    return {"reply": reply, "staged": tools.staged, "tools_used": used}


def friendly_error(exc: Exception) -> str:
    """Turn API errors into a sentence a coordinator can act on. Never includes the key."""
    try:
        import anthropic
    except ImportError:  # pragma: no cover
        return "The AI assistant isn't installed on this server."
    if isinstance(exc, anthropic.AuthenticationError):
        return "The AI key isn't valid. The app owner needs to update it in the app's secrets."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "The AI key doesn't have access to this model."
    if isinstance(exc, anthropic.RateLimitError):
        return "The AI is busy right now. Wait a minute and try again."
    if isinstance(exc, anthropic.APITimeoutError):
        return "The AI took too long to answer. Try a shorter question."
    if isinstance(exc, anthropic.APIConnectionError):
        return "Couldn't reach the AI service. Check the connection and try again."
    if isinstance(exc, anthropic.BadRequestError):
        return "The AI couldn't handle that request. Try asking another way."
    if isinstance(exc, anthropic.APIStatusError):
        return f"The AI service had a problem (error {exc.status_code}). Try again shortly."
    return "Something went wrong with the AI assistant. The rest of the app still works."
