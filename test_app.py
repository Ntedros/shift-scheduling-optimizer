"""Smoke tests for the web app, using Streamlit's built-in test runner (no browser needed)."""

from streamlit.testing.v1 import AppTest


def run_app():
    at = AppTest.from_file("app.py", default_timeout=120)
    at.run()
    return at


def test_app_loads_with_sample_team():
    at = run_app()
    assert not at.exception
    assert at.title[0].value == "24/7 Staff Scheduling Optimizer"


def test_build_schedule_shows_results():
    at = run_app()
    at.button[0].click().run()
    assert not at.exception
    assert any("Every shift is covered" in s.value for s in at.success)
    labels = [m.label for m in at.metric]
    assert "Labour cost" in labels and "Overtime hours" in labels
    overtime = next(m for m in at.metric if m.label == "Overtime hours")
    assert overtime.value == "0"


def test_impossible_rules_show_a_warning_not_a_crash():
    at = run_app()
    at.number_input(key="weekday_N").set_value(
        10
    ).run()  # far more night staff than the team has
    at.button[0].click().run()
    assert not at.exception
    assert at.warning
