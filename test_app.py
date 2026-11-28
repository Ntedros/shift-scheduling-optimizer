"""Smoke tests for the Streamlit app. Run with: pytest -q test_app.py"""

from streamlit.testing.v1 import AppTest


def fresh():
    at = AppTest.from_file("app.py", default_timeout=120)
    at.run()
    assert not at.exception
    return at


def build(at):
    next(b for b in at.button if b.label == "Build schedule").click().run()
    assert not at.exception
    return at


def test_app_loads_with_sample_data():
    at = fresh()
    assert any(b.label == "Build schedule now" for b in at.button)


def test_build_gives_a_clean_schedule():
    at = build(fresh())
    assert any("every rule is met" in s.value for s in at.success)
    ot = next(m for m in at.metric if m.label == "Overtime hours")
    assert ot.value == "0"


def test_views_render():
    at = build(fresh())
    for view in ["Week board", "Edit grid", "Drag and drop", "Chart"]:
        radio = next(r for r in at.radio if r.label == "View")
        radio.set_value(view).run()
        assert not at.exception, view


def test_lock_all_then_reoptimize_keeps_schedule():
    at = build(fresh())
    before = dict(at.session_state["schedule"])
    next(b for b in at.button if b.label == "Lock every shift as it is now").click().run()
    next(b for b in at.button if b.label == "Re-optimize the rest").click().run()
    assert not at.exception
    after = at.session_state["schedule"]
    assert {k: sorted(v) for k, v in before.items()} == {k: sorted(v) for k, v in after.items()}


def test_sick_call_auto_fix():
    at = build(fresh())
    who = at.session_state["sick_who"]
    first_day = sorted(sid.split("|")[1] for sid, names in at.session_state["schedule"].items() if who in names)[0]
    mode = next(r for r in at.radio if r.label == "How do you want to fill it?")
    mode.set_value("Let the app fix it with the fewest changes").run()
    next(b for b in at.button if b.label == "Find the fix").click().run()
    assert not at.exception
    next(b for b in at.button if b.label == "Apply these changes").click().run()
    assert not at.exception
    sched = at.session_state["schedule"]
    assert all(who not in names for sid, names in sched.items() if sid.split("|")[1] == first_day)
    assert any("every rule is met" in s.value for s in at.success)


def test_oversight_and_publish_flow():
    at = build(fresh())
    assert any(h.value == "Oversight" for h in at.sidebar.header)
    next(b for b in at.sidebar.button if b.label == "Publish this schedule").click().run()
    assert not at.exception
    assert at.session_state["published"] is not None
    sched = at.session_state["schedule"]
    sid = next(s for s, ns in sched.items() if ns)
    new = {**sched, sid: sched[sid][1:]}
    at.session_state["schedule"] = new
    at.run()
    assert not at.exception
    assert any("since you published" in w.value for w in at.sidebar.warning)


def test_ai_off_without_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
    at = build(fresh())
    assert any("AI assistant is off" in i.value for i in at.info)


def test_ai_chat_with_fake_client_stages_and_applies():
    from test_features import FakeClient, text, tool

    at = fresh()
    build(at)
    sched = at.session_state["schedule"]
    sid = next(s for s, ns in sched.items() if ns)
    home, day, code = sid.split("|")
    who = sched[sid][0]
    change = {"changes": [{"home": home, "date": day, "shift": code, "remove": who}], "reason": "test"}
    at.session_state["_ai_client"] = FakeClient(
        [[tool("propose_change", change)], [text("Press Apply if you agree.")]]
    )
    at.run()
    at.chat_input[0].set_value("Take them off").run()
    assert not at.exception
    assert at.session_state["ai_staged"] is not None
    assert who in at.session_state["schedule"][sid]  # not applied yet
    next(b for b in at.button if b.label == "Apply this change").click().run()
    assert not at.exception
    assert who not in at.session_state["schedule"][sid]
    assert at.session_state["locks"][(sid, who)] == 0


def test_question_cap(monkeypatch):
    from test_features import FakeClient, text

    monkeypatch.setenv("AI_MAX_QUESTIONS", "1")
    at = build(fresh())
    at.session_state["_ai_client"] = FakeClient([[text("one")], [text("two")]])
    at.run()
    at.chat_input[0].set_value("first").run()
    assert at.chat_input[0].disabled


def test_what_if_run_and_adopt():
    at = build(fresh())
    sel = next(s for s in at.selectbox if s.label == "Switch a home to 12-hour shifts")
    sel.set_value("Birch House")
    next(b for b in at.button if b.label == "Run scenario").click().run()
    assert not at.exception
    assert len(at.session_state["scenarios"]) == 1
    next(b for b in at.button if b.label == "Adopt this scenario").click().run()
    assert not at.exception
    codes = {sid.split("|")[2] for sid in at.session_state["schedule"] if sid.startswith("Birch House")}
    assert codes == {"LD", "LN"}


def test_groq_chat_in_the_app():
    from test_features import groq, groq_reply

    at = build(fresh())
    prov, _ = groq([groq_reply("Nobody is close to overtime.")])
    at.session_state["_ai_provider"] = prov
    at.run()
    at.chat_input[0].set_value("Anyone near overtime?").run()
    assert not at.exception
    assert at.session_state["ai_history"][-1]["content"] == "Nobody is close to overtime."
    assert any("Powered by Groq (free)" in c.value for c in at.caption)


def test_ai_error_shows_message_not_crash():
    from test_features import groq

    at = build(fresh())
    prov, _ = groq([401])
    at.session_state["_ai_provider"] = prov
    at.run()
    at.chat_input[0].set_value("Hi").run()
    assert not at.exception
    assert "isn't valid" in at.session_state["ai_history"][-1]["content"]


def test_gemini_chat_shows_data_note():
    from test_features import gemini, groq_reply

    at = build(fresh())
    prov, _ = gemini([groq_reply("Everyone is under 40 hours.")])
    at.session_state["_ai_provider"] = prov
    at.run()
    at.chat_input[0].set_value("Overtime?").run()
    assert not at.exception
    assert any("Google Gemini (free)" in c.value and "improve Google" in c.value for c in at.caption)
