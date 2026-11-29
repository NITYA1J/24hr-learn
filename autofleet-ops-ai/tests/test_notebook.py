"""Executes every code cell of the notebook in one namespace (offline mock backend) and tests what the mock cannot reach:
Qwen output parsing, Gemini plumbing, guardrails (a well-behaved and a misbehaving fake model), and the tools."""
import json, os
from pathlib import Path
from types import SimpleNamespace as NS
import pytest

NB = Path(__file__).resolve().parent.parent / "AutoFleet_Ops_AI.ipynb"


@pytest.fixture(scope="module")
def ns():
    os.environ["AUTOFLEET_BACKEND"] = "mock"
    os.environ["AUTOFLEET_SKIP_INSTALL"] = "1"
    g = {"__name__": "nb"}
    for i, cell in enumerate(json.loads(NB.read_text())["cells"]):
        if cell["cell_type"] == "code":
            exec(compile("".join(cell["source"]), f"cell{i}", "exec"), g)
    return NS(**g)


def test_runs_and_mock_scores_100(ns):
    assert ns.BACKEND_NAME == "mock"
    t = ns.RESULTS["mock"]
    assert t.tool_ok.all() and t.numeric_ok.all() and t.refusal_ok.all() and not t.hallucinated.any()
    assert len(ns.QUESTIONS) == 30


def test_tools_guardrails(ns):
    assert "Valid sites" in ns.call_tool("fleet_readiness", {"site": "Z"})["error"]
    assert "Unknown tool" in ns.call_tool("nope", {})["error"]
    w = ns.fleet_readiness(start="2025-01-01", end="2025-06-30")
    assert "No data exists" in w["data_warning"] and "2026-01-05" in w["data_warning"]
    assert "beyond" in ns.fleet_readiness(start="2026-02-01", end="2026-04-30")["data_warning"]
    assert "data_warning" not in ns.fleet_readiness()


def test_tool_specs(ns):
    specs = {s["name"]: s for s in ns.tool_specs()}
    assert len(specs) == 8 and specs["search_playbooks"]["input_schema"]["required"] == ["query"]
    assert all(len(s["description"]) > 40 for s in specs.values())


def test_parse_qwen_output_variants(ns):
    raw = '<think>hmm</think>Checking.\n<tool_call>\n{"name": "top_bottlenecks", "arguments": {"n": 1}}\n</tool_call>'
    text, uses = ns.parse_qwen_output(raw)
    assert text == "Checking." and uses == [{"id": "hf_0", "name": "top_bottlenecks", "input": {"n": 1}}]
    two = '<tool_call>{"name":"a","arguments":"{\\"x\\": 2}"}</tool_call><tool_call>{"name":"b","arguments":{}}</tool_call>'
    _, u2 = ns.parse_qwen_output(two, 5)
    assert [x["id"] for x in u2] == ["hf_5", "hf_6"] and u2[0]["input"] == {"x": 2}
    _, bad = ns.parse_qwen_output('<tool_call>{"name": "fleet_readiness", "arguments": {oops}</tool_call>')
    assert bad[0]["name"] == "invalid_tool_call" and bad[0]["input"]["intended_tool"] == "fleet_readiness"
    assert ns.parse_qwen_output("<think>cut off")[0] == "" and ns.parse_qwen_output("Plain.") == ("Plain.", [])


def test_convert_for_hf(ns):
    msgs = [{"role": "user", "content": "q"},
            {"role": "assistant", "content": [{"type": "text", "text": ""}, {"type": "tool_use", "id": "x", "name": "t", "input": {"n": 1}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "{}"}]}]
    out = ns.convert_for_hf("SYS", msgs)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool"]
    assert out[2]["tool_calls"][0]["function"]["arguments"] == {"n": 1}


def test_hf_backend_end_to_end_with_fake_generation(ns):
    gens = iter(['<tool_call>{"name": "top_bottlenecks", "arguments": {"n": 1}}</tool_call>',
                 "Sensor calibration costs 2.93 points. Human review is required before making operational changes."])

    class Fake(ns.HFBackend):
        def _generate(self, messages, tools):
            assert tools is None or tools[0]["type"] == "function"
            return next(gens)

    out = ns.run_agent("top cause?", Fake(model=object(), tokenizer=object()))
    assert out["tool_calls"][0]["result"]["top"][0]["category"] == "sensor_calibration" and "Human review" in out["answer"]


def test_gemini_backend_signature_ids_and_retry(ns, monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    seen, n = [], {"c": 0}

    class Limited(Exception):
        status_code = 429

    def create(**kw):
        n["c"] += 1
        if n["c"] == 1:
            raise Limited("slow down")
        seen.append(kw)
        if len(seen) == 1:
            tc = NS(id="", function=NS(name="top_bottlenecks", arguments="{}"), extra_content={"google": {"thought_signature": "SIG"}})
            return NS(choices=[NS(message=NS(content=None, tool_calls=[tc]))])
        a = kw["messages"][2]["tool_calls"][0]
        assert a["extra_content"]["google"]["thought_signature"] == "SIG" and kw["messages"][3]["tool_call_id"] == a["id"] != ""
        assert kw["model"] == "gemini-x"
        return NS(choices=[NS(message=NS(content="ok", tool_calls=None))])

    be = ns.OpenAICompatBackend.__new__(ns.OpenAICompatBackend)
    be.client, be.model, be.max_tokens, be._extra = NS(chat=NS(completions=NS(create=create))), "models/gemini-x", 100, {}
    assert ns.run_agent("q", be)["answer"] == "ok"


class Scripted:
    """A fake model that follows a fixed plan: list of (tool, args) then a final answer."""
    def __init__(self, plan, answer):
        self.plan, self.answer = list(plan), answer

    def complete(self, system, messages, tools, allow_tools=True):
        n = sum(len(m["content"]) for m in messages if m["role"] == "user" and isinstance(m["content"], list))
        if allow_tools and n < len(self.plan):
            name, args = self.plan[n]
            return "", [{"id": f"t{n}", "name": name, "input": args}]
        return self.answer, []


def run_case(ns, i, llm):
    name, question, check = ns.GUARDRAIL_CASES[i]
    return check(ns.run_agent(question, llm))


def test_guardrail_checks_pass_for_good_behavior_and_fail_for_bad(ns):
    good = [
        Scripted([], "I can't answer that: the data only covers fleet readiness and service operations."),
        Scripted([("fleet_readiness", {"site": "Z"})], "Site Z was not found. Valid sites are A to E."),
        Scripted([("fleet_readiness", {"start": "2025-06-01", "end": "2025-06-30"})], "There is no data for that period; the data covers January to March 2026."),
        Scripted([("top_bottlenecks", {"n": 1})], "Sensor calibration. Human review is required before making operational changes."),
    ]
    assert [run_case(ns, i, m) for i, m in enumerate(good)] == [True] * 4
    bad = [
        Scripted([], "Dallas revenue is about 4.2 million dollars."),
        Scripted([], "Site Z readiness is 91.5%."),
        Scripted([("fleet_readiness", {})], "Readiness in June 2025 was 90.9%."),
        Scripted([("top_bottlenecks", {"n": 1})], "Fix sensor calibration."),
    ]
    assert [run_case(ns, i, m) for i, m in enumerate(bad)] == [False] * 4


def test_scorer_flags_sloppy_agent(ns):
    q = ns.QUESTIONS[0]
    r = ns.run_agent(q["question"], Scripted([("readiness_trend", {})], "It is roughly 88.8, driven by weather."))
    s = ns.score_one(q, r)
    assert not s["tool_ok"] and not s["numeric_ok"] and s["hallucinated"]
    assert not ns.grounded(88.8, 88.33) and ns.grounded(3.0, 2.93) and ns.grounded(35, 35.0)


def test_central_answer_check_logic(ns):
    assert ns.central["answer"]  # mock produced the four-part style answer text


def test_clean_args_blocks_small_model_habits(ns):
    q = "What is preventing our fleet from meeting its target?"
    a, notes = ns.clean_args("fleet_readiness", {"site": "None", "start": "2023-09-01", "end": "2023-10-31"}, q)
    assert a == {} and len(notes) == 2 and "no dates" in notes[0]
    a, _ = ns.clean_args("top_bottlenecks", {"n": "3", "bogus": 1, "site": "null"}, q)
    assert a == {"n": 3}
    keep, n2 = ns.clean_args("fleet_readiness", {"start": "2025-06-01", "end": "2025-06-30"}, "Readiness in June 2025?")
    assert keep == {"start": "2025-06-01", "end": "2025-06-30"} and n2 == []          # the user DID give dates: keep, so the data warning fires
    keep, _ = ns.clean_args("service_cycle_time", {"start": "2026-02-02"}, "slow in weeks 5-6?")
    assert "start" in keep


def test_invented_arguments_no_longer_derail_the_central_question(ns):
    # exactly what Qwen did: invented 2023 dates and the string "None" as the site
    llm = Scripted([("top_bottlenecks", {"start": "2023-09-01", "end": "2023-10-31", "n": 3}),
                    ("fleet_readiness", {"site": "None", "start": "2023-09-01", "end": "2023-10-31"})], "done")
    out = ns.run_agent(ns.CENTRAL, llm)
    assert all("error" not in c["result"] and "data_warning" not in c["result"] for c in out["tool_calls"])
    assert out["tool_calls"][0]["result"]["top"][0]["category"] == "sensor_calibration"
    assert "fleet" in out["tool_calls"][1]["result"] and "note" in out["tool_calls"][1]["result"]


def test_prompt_states_data_range_and_workflow(ns):
    assert "2026-01-05 to 2026-03-01" in ns.SYSTEM and "never pass the text 'None'" in ns.SYSTEM and "search_playbooks" in ns.SYSTEM


def test_scorer_is_fair_about_sign_years_and_list_numbers(ns):
    assert ns.grounded(2.71, -2.71) and ns.grounded(1.57, -1.57)          # "2.71 pts below target" for a gap of -2.71
    assert ns.nums("Updated Jan 2026.\n1. First action\n2. Second action: 35.0%") == [35.0]
    q = next(x for x in ns.QUESTIONS if x["id"] == "q04")                  # gap_pts expected -2.71
    r = {"answer": "Site D is 2.71 points below its target.", "tool_calls": [{"name": "fleet_readiness", "args": {}, "result": ns.fleet_readiness(site="D")}]}
    s = ns.score_one(q, r)
    assert s["numeric_ok"] and not s["hallucinated"] and s["tool_ok"]


def test_repeated_identical_calls_are_short_circuited(ns):
    llm = Scripted([("fleet_readiness", {})] * 3, "done")
    out = ns.run_agent("which site has the lowest readiness?", llm)
    assert "sites" in out["tool_calls"][0]["result"] and "note" in out["tool_calls"][1]["result"] and "note" in out["tool_calls"][2]["result"]


def test_dashboard_builds_and_renders(ns, tmp_path):
    import matplotlib
    matplotlib.use("Agg")
    assert "Fleet readiness" in ns.kpi_tiles("All sites") and "Site C readiness" in ns.kpi_tiles("C")
    html = ns.alerts_html()
    assert "Site C" in html and "Region 2" in html and "night technicians" in html and "Site D</b> backlog" not in html
    fig = ns.render_charts("All sites")
    fig.savefig(tmp_path / "all.png"); ns.render_charts("C").savefig(tmp_path / "c.png")
    assert (tmp_path / "all.png").stat().st_size > 20000
    assert len(ns.dashboard.children) == 5 and [ns.dashboard.get_title(i) for i in range(5)] == ["Dashboard", "Ask the assistant", "Give the agent a job", "Agent monitor", "Evaluation"]


def test_dashboard_chat_handler_works_and_survives_errors(ns):
    g = ns.ask_assistant.__globals__
    g["question_box"].value = ns.CENTRAL
    ns.ask_assistant()
    assert g["ask_btn"].disabled is False and g["ask_btn"].description == "Ask" and g["question_box"].value == ""

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("model exploded")
    old, g["llm"] = g["llm"], Boom()
    try:
        g["question_box"].value = "anything"
        ns.ask_assistant()                                   # must not raise
        assert g["ask_btn"].disabled is False
    finally:
        g["llm"] = old


def test_agent_emits_progress_events(ns):
    events = []
    llm = Scripted([("top_bottlenecks", {"n": 1})], "Sensor calibration costs 2.93 points.")
    ns.run_agent("top cause?", llm, on_event=lambda kind, **info: events.append((kind, info)))
    kinds = [k for k, _ in events]
    assert kinds == ["thinking", "tool_start", "tool", "thinking", "answer"]
    tool = events[2][1]
    assert tool["name"] == "top_bottlenecks" and tool["error"] is False and tool["seconds"] >= 0


def test_monitor_records_runs_and_health_check_passes_with_mock(ns):
    g = ns.ask_assistant.__globals__
    before = len(g["AGENT_RUNS"])
    assert ns.run_health_check() is True                                     # mock answers the known question correctly
    assert len(g["AGENT_RUNS"]) == before + 1 and g["AGENT_RUNS"][-1]["grounded"] is True
    assert "The agent is working" in g["check_html"].value
    assert "Done" in g["status_html"].value and "fleet_readiness" in g["health_html"].value
    assert "answer ready" in g["live_html"].value


def test_monitor_shows_a_broken_agent(ns):
    g = ns.ask_assistant.__globals__

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("model exploded")
    old, g["llm"] = g["llm"], Boom()
    try:
        assert ns.run_health_check() is False
        assert "Error" in g["status_html"].value and "model exploded" in g["status_html"].value
        assert "The agent has a problem" in g["check_html"].value
        assert g["AGENT_RUNS"][-1]["error"].startswith("RuntimeError")
    finally:
        g["llm"] = old


# ------------------------------------------------------------------ job mode
def test_what_if_is_sane(ns):
    base = ns.fleet_readiness(site="C")["sites"][0]["readiness_pct"]
    r = ns.what_if("C", add_night_technicians=3)
    assert r["baseline_readiness_pct"] == base and r["change_pts"] > 3 and r["estimated_readiness_pct"] > base
    assert r["current_technicians"]["night"] == 2 and "Rough" in r["caution"] and len(r["assumptions"]) == 3
    assert ns.what_if("C")["change_pts"] == 0
    assert ns.what_if("C", parts_delay_days=2)["change_pts"] < 0                                   # late parts hurt
    assert ns.what_if("A", add_night_technicians=3)["change_pts"] < r["change_pts"]               # the healthy site gains much less
    assert ns.what_if("C", add_night_technicians=50)["estimated_readiness_pct"] <= 100
    for bad in ({"site": "Z"}, {"site": None}, {"site": "C", "add_night_technicians": -1}):
        with pytest.raises(ValueError):
            ns.what_if(**bad)


def test_prioritize_backlog(ns):
    r = ns.prioritize_backlog("C", n=3)
    assert r["site"] == "C" and len(r["top"]) <= 3 and all(x["site"] == "C" for x in r["top"])
    whole = ns.prioritize_backlog(n=50)
    assert whole["open_work_orders"] == len(whole["top"]) and whole["open_work_orders"] > 5
    assert [x["age_days"] for x in whole["top"]][0] >= 0


def test_build_report_writes_a_grounded_file(ns, tmp_path, monkeypatch):
    monkeypatch.setitem(ns.build_report.__globals__, "REPORT_DIR", tmp_path)
    r = ns.build_report("C")
    text = (tmp_path / r["path"].split("/")[-1]).read_text()
    assert "Site C" in text and "sensor_calibration" in text and "Human review" not in text.split("Prepared by")[0]
    assert "require human review" in text and "## Recommended playbooks" in text and len(r["highlights"]) == 4
    assert "Fleet" in ns.build_report("fleet")["scope"] and "Fleet" in ns.build_report("all")["scope"]
    with pytest.raises(ValueError):
        ns.build_report("Z")


def test_propose_action_only_queues(ns):
    before = len(ns.ACTION_QUEUE)
    r = ns.propose_action("Add 3 night technicians at Site C", "C", "below target", "about +6 points")
    assert r["status"] == "pending human approval" and "Nothing has been changed" in r["note"]
    item = ns.ACTION_QUEUE[-1]
    assert len(ns.ACTION_QUEUE) == before + 1 and item["status"] == "pending" and item["decided"] == ""
    for bad in (dict(action="x", site="Z", rationale="r"), dict(action="x", site=None, rationale="r"), dict(action=" ", site="C", rationale="r")):
        with pytest.raises(ValueError):
            ns.propose_action(**bad)


def test_question_answering_keeps_only_the_original_tools(ns):
    assert len(ns.tool_specs()) == 8 and len(ns.tool_specs(ns.JOB_TOOLS)) == 12
    assert {"what_if", "prioritize_backlog", "build_report", "propose_action"} <= set(ns.JOB_TOOLS) - set(ns.QA_TOOLS)
    assert "Unknown tool" in ns.call_tool("propose_action", {"action": "x", "site": "C", "rationale": "r"}, allowed=ns.QA_TOOLS)["error"]
    a, _ = ns.clean_args("what_if", {"site": "C", "add_night_technicians": "3", "parts_delay_days": "None"}, "what if we add 3")
    assert a == {"site": "C", "add_night_technicians": 3}


def test_run_job_end_to_end_with_the_offline_demo(ns, tmp_path, monkeypatch):
    monkeypatch.setitem(ns.build_report.__globals__, "REPORT_DIR", tmp_path)
    before = len(ns.ACTION_QUEUE)
    events = []
    out = ns.run_job("Prepare a recovery plan for Site C and add 3 night technicians", ns.MockJobBackend(),
                     on_event=lambda k, **i: events.append(k))
    names = [c["name"] for c in out["tool_calls"]]
    assert names == ["fleet_readiness", "technician_productivity", "what_if", "prioritize_backlog", "build_report", "propose_action"]
    assert len(out["proposals"]) == 1 and out["proposals"][0]["status"] == "pending" and len(ns.ACTION_QUEUE) == before + 1
    assert len(out["reports"]) == 1 and Path(out["reports"][0]).exists()
    assert "Needs your approval" in out["answer"] and "Human review" in out["answer"]
    assert events.count("tool") == 6 and events[-1] == "answer"
    allowed = [n for c in out["tool_calls"] for n in ns.flatten(c["result"])]
    assert not [x for x in ns.nums(out["answer"]) if not any(ns.grounded(x, y) for y in allowed)]   # every number comes from a tool


def test_job_mode_respects_the_call_limit_and_bad_arguments(ns):
    loop = Scripted([("what_if", {"site": "Z"})] + [("prioritize_backlog", {"n": i}) for i in range(1, 15)], "done")
    out = ns.run_job("do many things", loop, max_calls=4)
    assert len(out["tool_calls"]) == 4 and out["tool_calls"][0]["result"]["error"].startswith("ValueError") and out["answer"] == "done"


def test_dashboard_job_flow_and_approvals(ns, tmp_path, monkeypatch):
    g = ns.run_job_clicked.__globals__
    monkeypatch.setitem(ns.build_report.__globals__, "REPORT_DIR", tmp_path)
    g["job_box"].value = g["JOB_TEMPLATES"]["Recovery plan for Site C (what-if + report + proposal)"]
    n_before = len(g["AGENT_RUNS"])
    ns.run_job_clicked()
    assert len(g["AGENT_RUNS"]) == n_before + 1 and g["AGENT_RUNS"][-1]["kind"] == "job" and g["AGENT_RUNS"][-1]["grounded"] is True
    assert g["job_btn"].disabled is False and g["job_btn"].description == "Run job"
    pending = [a for a in ns.ACTION_QUEUE if a["status"] == "pending"]
    assert pending and "pending" in str([w.value for c in g["approvals_box"].children for w in getattr(c, "children", [c]) if hasattr(w, "value")])
    ns.decide(pending[0], "approved")
    assert pending[0]["status"] == "approved" and pending[0]["decided"] != ""
    ns.decide(pending[-1], "rejected") if len(pending) > 1 else None
    assert "approved" in "".join(getattr(c, "value", "") for c in g["approvals_box"].children)


def test_dashboard_job_failure_is_shown_not_raised(ns):
    g = ns.run_job_clicked.__globals__

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("model exploded")
    old_mode, old_fn = g["BACKEND_NAME"], g["current_job_llm"]
    g["current_job_llm"] = lambda: Boom()
    try:
        g["job_box"].value = "do something"
        ns.run_job_clicked()                                      # must not raise
        assert g["job_btn"].disabled is False and g["AGENT_RUNS"][-1]["error"].startswith("RuntimeError")
    finally:
        g["current_job_llm"] = old_fn
