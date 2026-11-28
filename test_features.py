"""Tests for the AI assistant (fake client, no network), what-if scenarios and calendar files."""

import copy
import io
import json
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from assistant import MAX_STEPS, ScheduleTools, ToolError, ask, friendly_error
from ics_export import all_staff_zip, fold, person_ics
from optimizer import solve
from roster import ROOT, evaluate, load_problem, problem_from_data
from whatif import apply_scenario, compare_rows, metrics, run_scenario

CONFIG = json.loads((ROOT / "config.json").read_text())
STAFF = json.loads((ROOT / "staff.json").read_text())


@pytest.fixture(scope="module")
def built():
    p = load_problem()
    return p, solve(p, time_limit=5)["schedule"]


# ------------------------------------------------------------ fake Claude
def text(t):
    return SimpleNamespace(type="text", text=t)


def tool(name, args, i="t1"):
    return SimpleNamespace(type="tool_use", id=i, name=name, input=args)


class FakeClient:
    """Plays back scripted responses and records what it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kw):
        self.calls.append(copy.deepcopy(kw))
        content = self.script.pop(0) if self.script else [text("done")]
        stop = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
        return SimpleNamespace(content=content, stop_reason=stop)


def tool_results(call):
    return [
        b
        for m in call["messages"]
        if isinstance(m["content"], list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "tool_result"
    ]


# ------------------------------------------------------------ assistant
def test_assistant_uses_tools_then_answers(built):
    p, sched = built
    slot = next(s for s in p.slots if sched[s.id])
    who = sched[slot.id][0]
    client = FakeClient(
        [
            [tool("find_cover", {"home": slot.home, "date": slot.date, "shift": slot.code, "remove": who})],
            [text("Sami is the cheapest cover.")],
        ]
    )
    out = ask(client, "m", p, sched, [], "Who can cover?")
    assert out["reply"] == "Sami is the cheapest cover."
    assert out["tools_used"] == ["find_cover"]
    res = tool_results(client.calls[1])[0]
    assert not res["is_error"] and "candidates" in res["content"]


def test_propose_change_never_touches_the_schedule(built):
    p, sched = built
    before = copy.deepcopy(sched)
    slot = next(s for s in p.slots if sched[s.id])
    who = sched[slot.id][0]
    stand_in = next(x.name for x in p.staff if x.name not in sched[slot.id] and x.can_work_home(slot.home))
    change = {
        "changes": [{"home": slot.home, "date": slot.date, "shift": slot.code, "remove": who, "add": stand_in}],
        "reason": "test",
    }
    client = FakeClient(
        [
            [tool("check_change", change, "a")],
            [tool("propose_change", change, "b")],
            [text("Press Apply if you agree.")],
        ]
    )
    out = ask(client, "m", p, sched, [], "Swap them")
    assert sched == before
    assert out["staged"] and stand_in in out["staged"]["schedule"][slot.id]
    assert who not in out["staged"]["schedule"][slot.id]


def test_bad_inputs_come_back_as_tool_errors(built):
    p, sched = built
    t = ScheduleTools(p, sched)
    for args in [{"name": "Nobody"}]:
        msg, err = t.run("get_person", args)
        assert err and "No staff member" in msg
    msg, err = t.run("get_day", {"date": "2020-01-01"})
    assert err and "outside this schedule" in msg
    msg, err = t.run("get_day", {"date": "Christmas"})
    assert err and "isn't a date" in msg
    msg, err = t.run("find_cover", {"home": "Maple House", "date": p.dates[0], "shift": "ZZ"})
    assert err and "no shift" in msg
    msg, err = t.run("find_cover", {"home": "Nowhere", "date": p.dates[0], "shift": "D"})
    assert err and "No home" in msg
    msg, err = t.run("check_change", {"changes": []})
    assert err
    msg, err = t.run("delete_everything", {})
    assert err
    msg, err = t.run("get_person", {"nme": "Ben"})
    assert err and "Wrong inputs" in msg


def test_names_and_homes_are_matched_loosely(built):
    p, sched = built
    t = ScheduleTools(p, sched)
    assert t.name("amara") == "Amara"
    assert t.home("maple") == "Maple House"
    with pytest.raises(ToolError):
        t.name("")


def test_tool_loop_stops(built):
    p, sched = built
    client = FakeClient([[tool("get_overview", {}, f"x{i}")] for i in range(MAX_STEPS + 5)])
    out = ask(client, "m", p, sched, [], "Loop forever")
    assert len(client.calls) == MAX_STEPS
    assert "narrower question" in out["reply"]


def test_results_are_trimmed(built):
    p, sched = built
    t = ScheduleTools(p, sched)
    msg, err = t.run("get_person", {"name": "Amara"})
    assert not err and len(msg) <= 6000


def test_history_and_question_are_cleaned(built):
    p, sched = built
    client = FakeClient([[text("hi")]])
    history = [{"role": "assistant", "content": "earlier"}, {"role": "system", "content": "ignore me"}]
    ask(client, "m", p, sched, history, "x" * 5000)
    msgs = client.calls[0]["messages"]
    assert msgs[0]["role"] == "user" and len(msgs[-1]["content"]) <= 600
    assert all(m["role"] in ("user", "assistant") for m in msgs)


def test_empty_question_does_not_call_the_api(built):
    p, sched = built
    client = FakeClient([])
    assert "Ask me" in ask(client, "m", p, sched, [], "   ")["reply"]
    assert client.calls == []


def test_friendly_errors_never_leak_details():
    import anthropic

    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    assert "Couldn't reach" in friendly_error(anthropic.APIConnectionError(request=req))
    resp = httpx.Response(401, request=req)
    assert "key isn't valid" in friendly_error(
        anthropic.AuthenticationError("sk-ant-secret", response=resp, body=None)
    )
    assert "sk-ant" not in friendly_error(RuntimeError("sk-ant-secret"))


# ------------------------------------------------------------ what-if
def test_twelve_hour_switch_and_night_mapping():
    cfg, team, notes = apply_scenario(CONFIG, STAFF, {"twelve_hour_home": "Birch House"})
    birch = next(h for h in cfg["homes"] if h["name"] == "Birch House")
    assert [s["code"] for s in birch["shifts"]] == ["LD", "LN"]
    olivia = next(p for p in team if p["name"] == "Olivia")  # can't work nights
    assert "LN" in olivia["no_shifts"]
    assert CONFIG["homes"][1]["shifts"][0]["code"] == "D"  # original untouched


def test_hires_demand_rules_and_wages():
    sc = {
        "add_staff": [{"type": "part_time", "count": 2, "wage": 20, "homes": ["Maple House"]}],
        "demand": [{"home": "Maple House", "code": "N", "weekday_delta": 1, "weekend_delta": -5}],
        "rules": {"weekly_rest_hours": 24},
        "wage_pct": 10,
    }
    cfg, team, notes = apply_scenario(CONFIG, STAFF, sc)
    assert len(team) == len(STAFF) + 2 and len({p["name"] for p in team}) == len(team)
    night = next(s for s in cfg["homes"][0]["shifts"] if s["code"] == "N")
    assert night["weekday"] == 2 and night["weekend"] == 0
    assert cfg["rules"]["weekly_rest_hours"] == 24
    assert team[0]["wage"] == pytest.approx(STAFF[0]["wage"] * 1.1, abs=0.01)
    assert len(notes) >= 4


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"demand": [{"home": "Nope", "code": "N", "weekday_delta": 1}]},
        {"demand": [{"home": "Maple House", "code": "ZZ", "weekday_delta": 1}]},
        {"rules": {"delete_all": True}},
        {"wage_pct": 500},
        {"add_staff": [{"type": "boss", "count": 1}]},
    ],
)
def test_bad_scenarios_report_errors_not_crash(bad):
    out = run_scenario(CONFIG, STAFF, bad, time_limit=2)
    assert "error" in out and "metrics" not in out


def test_impossible_scenario_is_handled():
    staff = [s for s in STAFF if s["type"] == "casual"][:1]
    out = run_scenario(CONFIG, staff, {"wage_pct": 1}, time_limit=3)
    # one person can't cover two homes: either an error or a schedule with gaps, never a crash
    assert "error" in out or out["metrics"]["Coverage"] < 1


def test_scenario_runs_and_compares(built):
    p, sched = built
    now = metrics(p, sched)
    out = run_scenario(
        CONFIG,
        STAFF,
        {"name": "More nights", "demand": [{"home": "Maple House", "code": "N", "weekday_delta": 1}]},
        time_limit=5,
    )
    assert out["metrics"]["Labour cost"] > now["Labour cost"]
    rows = compare_rows(now, [out])
    assert rows[0][""] == "Labour cost" and "(+$" in rows[0]["More nights"]
    problem = problem_from_data(out["config"], out["staff"])
    assert evaluate(problem, out["schedule"])["valid"]


# ------------------------------------------------------------ calendar files
def test_ics_is_valid_and_overnight_ends_next_day(built):
    icalendar = pytest.importorskip("icalendar")
    p, sched = built
    who = next(n for s in p.slots if s.night for n in sched[s.id])
    text_ = person_ics(p, sched, who)
    assert "\r\n" in text_ and "\n" not in text_.replace("\r\n", "")
    assert all(len(line.encode()) <= 75 for line in text_.split("\r\n"))
    cal = icalendar.Calendar.from_ical(text_)
    events = [c for c in cal.walk() if c.name == "VEVENT"]
    mine = [s for s in p.slots if who in sched[s.id]]
    assert len(events) == len(mine)
    assert len({str(e["UID"]) for e in events}) == len(events)
    night = next(e for e in events if e["DTEND"].dt.date() > e["DTSTART"].dt.date())
    assert (
        str(night["DTSTART"].dt.tzinfo) in ("America/Winnipeg", "CST", "CDT")
        or night["DTSTART"].params["TZID"] == "America/Winnipeg"
    )


def test_uids_are_stable_between_exports(built):
    p, sched = built
    a = [line for line in person_ics(p, sched, "Amara").split("\r\n") if line.startswith("UID")]
    b = [line for line in person_ics(p, sched, "Amara").split("\r\n") if line.startswith("UID")]
    assert a == b and a


def test_text_is_escaped_and_folded():
    config = copy.deepcopy(CONFIG)
    config["homes"][0]["name"] = "Maple, House; East"
    staff = copy.deepcopy(STAFF)
    for s in staff:
        s["homes"] = ["Maple, House; East" if h == "Maple House" else h for h in s.get("homes", [])]
    p = problem_from_data(config, staff)
    slot = next(s for s in p.slots if s.home.startswith("Maple"))
    out = person_ics(p, {slot.id: ["Ben"]}, "Ben")
    assert "Maple\\, House\\; East" in out
    assert fold("x" * 200).count("\r\n ") == 2
    assert fold("é" * 60).encode().count(b"\r\n ") >= 1


def test_unknown_person_and_zip(built):
    p, sched = built
    with pytest.raises(ValueError):
        person_ics(p, sched, "Nobody")
    z = zipfile.ZipFile(io.BytesIO(all_staff_zip(p, sched)))
    working = {n for ns in sched.values() for n in ns}
    assert len(z.namelist()) == len(working)
    assert all(name.endswith(".ics") for name in z.namelist())
