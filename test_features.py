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


# ------------------------------------------------------------ Groq (free) provider, with a fake HTTP server
from assistant import AIError  # noqa: E402
from free_ai import CEREBRAS_URL, GEMINI_URL, GROQ_URL, CerebrasProvider, GeminiProvider, GroqProvider  # noqa: E402


def groq_reply(content=None, calls=None):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [
            {
                "id": f"c{i}",
                "type": "function",
                "function": {"name": n, "arguments": a if isinstance(a, str) else json.dumps(a)},
            }
            for i, (n, a) in enumerate(calls)
        ]
    return {"choices": [{"message": msg, "finish_reason": "tool_calls" if calls else "stop"}]}


class FakeGroq:
    """A scripted Groq server. Each item is a reply dict or an HTTP status code."""

    def __init__(self, script, url=GROQ_URL):
        self.script, self.requests, self.url = list(script), [], url

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == self.url
        self.requests.append(json.loads(request.content))
        item = self.script.pop(0) if self.script else groq_reply("done")
        if isinstance(item, int):
            return httpx.Response(item, json={"error": {"message": "nope", "code": "x"}})
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):  # (status, json body)
            return httpx.Response(item[0], json=item[1])
        return httpx.Response(200, json=item)


def groq(script, **kw):
    fake = FakeGroq(script)
    prov = GroqProvider("gsk_test_key", transport=httpx.MockTransport(fake), **kw)
    prov.retry_pause = 0
    return prov, fake


def test_groq_tool_loop_and_staging(built):
    p, sched = built
    before = copy.deepcopy(sched)
    slot = next(s for s in p.slots if sched[s.id])
    who = sched[slot.id][0]
    change = {"changes": [{"home": slot.home, "date": slot.date, "shift": slot.code, "remove": who}]}
    prov, fake = groq(
        [
            groq_reply(
                calls=[("find_cover", {"home": slot.home, "date": slot.date, "shift": slot.code, "remove": who})]
            ),
            groq_reply(calls=[("propose_change", change)]),
            groq_reply("Here's my suggestion. Press Apply if you agree."),
        ]
    )
    out = prov.ask(p, sched, [], "Take them off")
    assert out["tools_used"] == ["find_cover", "propose_change"]
    assert out["staged"] and who not in out["staged"]["schedule"][slot.id]
    assert sched == before
    tool_msgs = [m for m in fake.requests[-1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 2 and all(len(m["content"]) <= 2500 for m in tool_msgs)
    assert fake.requests[0]["messages"][0]["role"] == "system"
    assert fake.requests[0]["tools"][0]["type"] == "function"


def test_groq_bad_json_arguments_are_recovered(built):
    p, sched = built
    prov, fake = groq([groq_reply(calls=[("get_person", "{not json")]), groq_reply("Sorry, fixed.")])
    out = prov.ask(p, sched, [], "Who is Ben?")
    assert out["reply"] == "Sorry, fixed."
    tool_msg = next(m for m in fake.requests[1]["messages"] if m["role"] == "tool")
    assert "valid JSON" in tool_msg["content"]


def test_groq_rate_limit_falls_back_once(built):
    p, sched = built
    prov, fake = groq([429, groq_reply("From the backup model.")])
    out = prov.ask(p, sched, [], "Hi")
    assert out["reply"] == "From the backup model."
    assert fake.requests[0]["model"] != fake.requests[1]["model"]
    prov2, _ = groq([429, 429])
    with pytest.raises(AIError, match="at its limit"):
        prov2.ask(p, sched, [], "Hi")


@pytest.mark.parametrize(
    "status,words", [(401, "isn't valid"), (413, "too much"), (400, "couldn't handle"), (501, "error 501")]
)
def test_groq_errors_are_plain_and_hide_the_key(built, status, words):
    p, sched = built
    prov, _ = groq([status])
    with pytest.raises(AIError) as exc:
        prov.ask(p, sched, [], "Hi")
    assert words in str(exc.value) and "gsk_" not in str(exc.value)


def test_groq_timeout_and_connection_errors(built):
    p, sched = built
    req = httpx.Request("POST", GROQ_URL)
    for err, words in [
        (httpx.ReadTimeout("slow", request=req), "too long"),
        (httpx.ConnectError("down", request=req), "Couldn't reach"),
    ]:
        prov, _ = groq([err, err])
        with pytest.raises(AIError, match=words):
            prov.ask(p, sched, [], "Hi")


def test_groq_loop_limit_and_key_header(built):
    p, sched = built
    prov, fake = groq([groq_reply(calls=[("get_overview", {})])] * 10)
    out = prov.ask(p, sched, [], "loop")
    assert len(fake.requests) == MAX_STEPS and "narrower question" in out["reply"]
    with pytest.raises(AIError):
        GroqProvider("")


def gemini(script, **kw):
    fake = FakeGroq(script, url=GEMINI_URL)
    prov = GeminiProvider("AIza_test_key", transport=httpx.MockTransport(fake), **kw)
    prov.retry_pause = 0
    return prov, fake


def test_gemini_tool_loop_uses_its_own_url_and_models(built):
    p, sched = built
    prov, fake = gemini([groq_reply(calls=[("get_overview", {})]), groq_reply("All shifts are covered.")])
    out = prov.ask(p, sched, [], "How are we doing?")
    assert out["reply"] == "All shifts are covered." and out["tools_used"] == ["get_overview"]
    assert fake.requests[0]["model"].startswith("gemini")
    assert prov.label == "Google Gemini (free)"


def test_gemini_bad_key_comes_back_as_400(built):
    p, sched = built
    body = [
        {
            "error": {
                "code": 400,
                "message": "API key not valid. Please pass a valid API key.",
                "status": "INVALID_ARGUMENT",
            }
        }
    ]
    prov, _ = gemini([(400, body)])
    with pytest.raises(AIError) as exc:
        prov.ask(p, sched, [], "Hi")
    assert "Gemini key isn't valid" in str(exc.value) and "AIza" not in str(exc.value)


def test_gemini_rate_limit_falls_back_to_lite(built):
    p, sched = built
    prov, fake = gemini([429, groq_reply("ok")])
    assert prov.ask(p, sched, [], "Hi")["reply"] == "ok"
    assert fake.requests[1]["model"] == "gemini-3.5-flash-lite"


def test_unexpected_response_shape_is_handled(built):
    p, sched = built
    prov, _ = gemini([(200, {"nothing": "here"})])
    with pytest.raises(AIError, match="unexpected"):
        prov.ask(p, sched, [], "Hi")


def test_busy_main_model_uses_backup_then_gives_a_plain_message(built):
    p, sched = built
    prov, fake = gemini([503, groq_reply("Answered by the backup model.")])
    assert prov.ask(p, sched, [], "Hi")["reply"] == "Answered by the backup model."
    assert fake.requests[1]["model"] == "gemini-3.5-flash-lite"
    prov2, _ = gemini([503, 503])
    with pytest.raises(AIError, match="busy"):
        prov2.ask(p, sched, [], "Hi")


def test_gemini_sends_low_thinking_and_room_for_tokens(built):
    p, sched = built
    prov, fake = gemini([groq_reply("ok")])
    prov.ask(p, sched, [], "Hi")
    assert fake.requests[0]["reasoning_effort"] == "low"
    assert fake.requests[0]["max_tokens"] >= 2000
    prov2, fake2 = groq([groq_reply("ok")])
    prov2.ask(p, sched, [], "Hi")
    assert "reasoning_effort" not in fake2.requests[0]


def test_timeout_tries_the_faster_backup(built):
    p, sched = built
    req = httpx.Request("POST", GEMINI_URL)
    prov, fake = gemini([httpx.ReadTimeout("slow", request=req), groq_reply("Backup was quick.")])
    assert prov.ask(p, sched, [], "Hi")["reply"] == "Backup was quick."


def test_time_budget_stops_long_conversations(built):
    p, sched = built
    prov, _ = gemini([groq_reply(calls=[("get_overview", {})])] * 10)
    prov.time_budget = -1
    out = prov.ask(p, sched, [], "loop")
    assert "stopped" in out["reply"]


def cerebras(script, **kw):
    fake = FakeGroq(script, url=CEREBRAS_URL)
    prov = CerebrasProvider("csk_test_key", transport=httpx.MockTransport(fake), **kw)
    prov.retry_pause = 0
    return prov, fake


def test_cerebras_tool_loop_and_fallback(built):
    p, sched = built
    prov, fake = cerebras([429, groq_reply(calls=[("get_overview", {})]), groq_reply("Nobody is over 40 hours.")])
    out = prov.ask(p, sched, [], "Anyone near overtime?")
    assert out["reply"] == "Nobody is over 40 hours."
    assert fake.requests[0]["model"] == "gpt-oss-120b" and fake.requests[1]["model"] == "qwen-3.8-27b"
    assert prov.label == "Cerebras (free)"
    assert "reasoning_effort" not in fake.requests[0]
    # every tool call gets exactly one answer, which Cerebras checks strictly
    last = fake.requests[-1]["messages"]
    ids = [c["id"] for m in last if m["role"] == "assistant" for c in m.get("tool_calls", [])]
    answered = [m["tool_call_id"] for m in last if m["role"] == "tool"]
    assert ids == answered


def test_cerebras_bad_key(built):
    p, sched = built
    prov, _ = cerebras([401])
    with pytest.raises(AIError) as exc:
        prov.ask(p, sched, [], "Hi")
    assert "Cerebras key isn't valid" in str(exc.value) and "csk_" not in str(exc.value)
