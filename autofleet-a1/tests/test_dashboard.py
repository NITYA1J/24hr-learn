"""Dashboard logic without a browser: KPI panels, alerts, chat handler (offline model), friendly errors."""
import pytest
gr = pytest.importorskip("gradio")
import app


def test_kpi_view_all_and_single_site():
    head, sites, trend, bn, backlog, alerts = app.kpi_view("All sites")
    assert "90.9%" in head and len(sites) == 5 and set(trend.region) == {"R1", "R2", "fleet"}
    assert bn.iloc[0].cause == "sensor_calibration" and len(backlog) == 5
    head_c, *_ , = app.kpi_view("C")
    assert "Site C" in head_c and "85.1%" in head_c


def test_alerts_surface_all_planted_problems():
    a = app.alerts_md()
    assert "Site C" in a and "sensor_calibration" in a and "Region 2" in a and "night technicians" in a
    assert "Site D** backlog" not in a                           # only the real outlier (Site C) is flagged
    assert "Site A" not in a.split("Biggest cause")[0]          # healthy control is not flagged below target


def test_chat_offline_answers_and_traces_tools():
    q = app.EXAMPLES[0]
    hist, cleared, trace, status = app.ask(q, [], app.OFFLINE, "", "", "")
    assert hist[-1]["role"] == "assistant" and "Findings" in hist[-1]["content"]
    assert cleared == "" and len(trace["tool_calls"]) >= 1 and "tool call" in status


def test_missing_key_is_a_friendly_message_not_a_crash():
    hist, *_ = app.ask("hello", [], "Gemini", "", "", "")
    assert "No API key" in hist[-1]["content"]


def test_followup_context_is_added_for_real_models_only():
    h = [{"role": "user", "content": "How is Site C?"}, {"role": "assistant", "content": "85.1%"}]
    assert "Conversation so far" in app.with_context("and Site B?", h)
    assert app.with_context("x", []) == "x"


def test_ui_builds():
    assert app.build_ui() is not None
