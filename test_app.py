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
    assert any("Press **Build schedule**" in i.value for i in at.info)


def test_build_gives_a_clean_schedule():
    at = build(fresh())
    assert any("every rule is met" in s.value for s in at.success)
    ot = next(m for m in at.metric if m.label == "Overtime hours")
    assert ot.value == "0"


def test_views_render():
    at = build(fresh())
    for view in ["Grid", "Drag and drop", "By person", "Chart"]:
        radio = next(r for r in at.radio if r.label == "How do you want to work?")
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
