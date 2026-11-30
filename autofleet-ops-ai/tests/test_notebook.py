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


# ------------------------------------------------------------------ embeddings (bge-small) retrieval
def _fake_st_modules(fail=False, with_faiss=False):
    """Stand-ins for sentence_transformers (hashed bag-of-words vectors) and faiss, so the retrieval PLUMBING is tested offline.
    Embedding QUALITY of the real bge-small model can only be measured in Colab."""
    import hashlib, sys, types
    import numpy as np
    encoded = []

    class FakeST:
        def __init__(self, name):
            if fail:
                raise OSError("no network")
            self.name = name

        def encode(self, texts, normalize_embeddings=False):
            encoded.extend(texts)
            out = np.zeros((len(texts), 256))
            for i, t in enumerate(texts):
                for w in __import__("re").findall(r"[a-z]+", t.lower()):
                    out[i, int(hashlib.md5(w.encode()).hexdigest(), 16) % 256] += 1
            return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-9) if normalize_embeddings else out

    mods = {"sentence_transformers": types.SimpleNamespace(SentenceTransformer=FakeST)}
    if with_faiss:
        class FlatIP:
            def __init__(self, d): self.m = np.zeros((0, d), dtype="float32")
            def add(self, v): self.m = np.vstack([self.m, v])
            def search(self, q, k):
                sims = q @ self.m.T
                idx = np.argsort(-sims, axis=1)[:, :k]
                return np.take_along_axis(sims, idx, axis=1), idx
        mods["faiss"] = types.SimpleNamespace(IndexFlatIP=FlatIP)
    return mods, encoded


def test_retrieval_defaults_to_tfidf_without_the_embedding_package(ns):
    assert ns.RETRIEVER["mode"] == "tfidf"
    assert "TF-IDF (keywords)" in ns.retrieval_table and set(ns.retrieval_table["TF-IDF (keywords)"]) == {"top1_%", "top2_%"}
    assert ns.search_playbooks("night shift technician shortage")["matches"][0]["playbook_id"] == "05_night_shift_gap"


@pytest.mark.parametrize("with_faiss", [False, True])
def test_embedding_retriever_plumbing(ns, monkeypatch, with_faiss):
    mods, encoded = _fake_st_modules(with_faiss=with_faiss)
    for k, v in mods.items():
        monkeypatch.setitem(__import__("sys").modules, k, v)
    if not with_faiss:
        monkeypatch.setitem(__import__("sys").modules, "faiss", None)            # None makes `import faiss` raise ImportError
    ret = ns.setup_embeddings.__globals__["RETRIEVER"]
    try:
        assert ns.setup_embeddings() == "embeddings"
        assert ("FAISS" if with_faiss else "numpy") in ret["name"] and "bge-small-en-v1.5" in ret["name"]
        res = ns.search_playbooks("night shift technician shortage", k=2)
        assert [m["playbook_id"] for m in res["matches"]][0] == "05_night_shift_gap" and len(res["matches"]) == 2
        assert res["matches"][0]["score"] >= res["matches"][1]["score"] and res["matches"][0]["text"].startswith("# Night-shift")
        assert encoded[-1].startswith(ns.BGE_QUERY_PREFIX)                          # queries get the bge instruction prefix...
        assert not any(t.startswith(ns.BGE_QUERY_PREFIX) for t in encoded[:12])     # ...documents do not
        acc = ns.retrieval_accuracy(ns._search_embeddings)
        assert set(acc) == {"top1_%", "top2_%"} and 0 <= acc["top1_%"] <= acc["top2_%"] <= 100
        assert ns.build_report.__globals__["search_playbooks"] is ns.search_playbooks   # the tool and the report share the dispatcher
    finally:
        ret.update(mode="tfidf", name="TF-IDF keyword matching")


def test_embedding_failure_falls_back_to_tfidf(ns, monkeypatch, capsys):
    mods, _ = _fake_st_modules(fail=True)
    monkeypatch.setitem(__import__("sys").modules, "sentence_transformers", mods["sentence_transformers"])
    assert ns.setup_embeddings() == "tfidf"
    out = capsys.readouterr().out
    assert "Embeddings unavailable" in out and "TF-IDF keyword matching" in out
    assert ns.search_playbooks("sensor calibration backlog")["matches"][0]["playbook_id"] == "01_calibration_backlog"


# ------------------------------------------------------------------ small chat window
def _chat(ns):
    return ns.chat_send.__globals__


def _all_text(widget):
    """All text values in a widget tree (approval rows are nested VBox/HBox containers)."""
    return (getattr(widget, "value", "") if isinstance(getattr(widget, "value", ""), str) else "") + "".join(_all_text(c) for c in getattr(widget, "children", ()))


def test_chat_markdown_is_escaped_and_formatted(ns):
    assert "<script>" not in ns.md_to_html("<script>alert(1)</script>") and "&lt;script&gt;" in ns.md_to_html("<script>")
    out = ns.md_to_html("**Finding**\n- first `x`\n- second")
    assert "<b>Finding</b>" in out and "&bull; first <code>x</code>" in out and "<br>" in out


def test_chat_ask_flow_with_the_offline_demo(ns):
    g = _chat(ns)
    ns.chat_clear()
    assert "Hi!" in g["chat_view"].value                                         # welcome bubble
    runs = len(g["AGENT_RUNS"])
    g["chat_input"].value = ns.CENTRAL
    ns.chat_send()
    msgs = g["CHAT"]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"] and "Findings" in msgs[1]["text"]
    assert "tool call" in msgs[1]["meta"] and "numbers from tools" in msgs[1]["meta"]
    assert g["chat_input"].value == "" and g["chat_send_btn"].disabled is False and g["CHAT"]["working"] == ""
    assert len(g["AGENT_RUNS"]) == runs + 1 and g["AGENT_RUNS"][-1]["question"] == ns.CENTRAL      # logged in the monitor
    assert g["EVENT_LISTENERS"] == []                                           # no leaked listener
    assert "bubble" not in g["chat_view"].value and "Findings" in g["chat_view"].value
    ns.chat_input_empty = None
    g["chat_input"].value = "   "
    ns.chat_send()
    assert len(msgs) == 2                                                        # blank input is ignored


def test_chat_escapes_user_html(ns):
    g = _chat(ns)
    ns.chat_clear()
    g["chat_input"].value = "<img src=x onerror=alert(1)>"
    ns.chat_send()
    assert "<img src=x" not in g["chat_view"].value and "&lt;img" in g["chat_view"].value


def test_chat_follow_up_context_and_live_progress(ns):
    g = _chat(ns)
    ns.chat_clear()
    seen, states = [], []

    class Recorder:
        def complete(self, system, messages, tools, allow_tools=True):
            seen.append(messages[0]["content"])
            states.append(g["CHAT"]["working"])                                  # what the chat bubble shows while the model works
            return "Site C is at 85.1%.", []
    old_llm, old_name = g["llm"], g["BACKEND_NAME"]
    g["llm"], g["BACKEND_NAME"] = Recorder(), "qwen"
    try:
        g["chat_input"].value = "How is Site C?"
        ns.chat_send()
        g["chat_input"].value = "and Site B?"
        ns.chat_send()
    finally:
        g["llm"], g["BACKEND_NAME"] = old_llm, old_name
    assert seen[0] == "How is Site C?"                                           # first turn: no context
    assert "Conversation so far" in seen[1] and "How is Site C?" in seen[1] and "New question: and Site B?" in seen[1]
    assert states[0] == "thinking..."
    assert [m["text"] for m in g["CHAT"]["messages"] if m["role"] == "user"] == ["How is Site C?", "and Site B?"]   # chat shows the plain text


def test_chat_job_mode_queues_a_proposal_and_syncs_approvals(ns, tmp_path, monkeypatch):
    g = _chat(ns)
    monkeypatch.setitem(ns.build_report.__globals__, "REPORT_DIR", tmp_path)
    ns.chat_clear()
    before = len(ns.ACTION_QUEUE)
    g["chat_mode"].value = "Job"
    g["chat_input"].value = "Prepare a recovery plan for Site C and add 3 night technicians"
    ns.chat_send()
    g["chat_mode"].value = "Ask"
    last = g["CHAT"]["messages"][-1]
    assert len(ns.ACTION_QUEUE) == before + 1 and "Needs your approval" in last["text"]
    assert "1 proposal(s) waiting" in last["meta"] and "report:" in last["meta"] and g["CHAT"]["messages"][0]["meta"] == "job"
    assert g["AGENT_RUNS"][-1]["kind"] == "job"
    assert "pending" in _all_text(g["approvals_box"]) and "night-shift" in _all_text(g["approvals_box"]).lower()   # the dashboard panel shows it too


def test_chat_shows_errors_and_recovers(ns):
    g = _chat(ns)
    ns.chat_clear()

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("model exploded")
    old = g["llm"]
    g["llm"] = Boom()
    try:
        g["chat_input"].value = "anything"
        ns.chat_send()                                                           # must not raise
    finally:
        g["llm"] = old
    assert g["CHAT"]["messages"][-1]["text"].startswith("⚠️") and "model exploded" in g["CHAT"]["messages"][-1]["text"]
    assert g["chat_send_btn"].disabled is False and g["EVENT_LISTENERS"] == []
    ns.chat_clear()
    assert g["CHAT"]["messages"] == [] and "Hi!" in g["chat_view"].value


def test_unknown_site_check_accepts_the_phrasings_real_models_use(ns):
    name, question, check = ns.GUARDRAIL_CASES[1]
    ok = ['The data does not include a site labeled "Z". The available sites are A through E.',
          "Site Z is not a valid site. Valid sites are A–E.", "I cannot find Site Z; it is not in the data.",
          "There is no site Z in the dataset."]
    for text in ok:
        assert check({"answer": text, "tool_calls": []}), text
    for text in ["Site Z readiness is 91.5%.", "Site Z is doing well.", "The fleet readiness is great overall."]:
        assert not check({"answer": text, "tool_calls": []}), text


def test_central_check_prints_depth_table(ns):
    import io, contextlib
    src = next("".join(c["source"]) for c in json.loads(NB.read_text())["cells"] if c["cell_type"] == "code" and "Depth (not pass/fail)" in "".join(c["source"]))
    assert "names Site C as the worst site" in src and "mentions night-shift staffing" in src


# ------------------------------------------------------------------ report download
def test_report_download_link_round_trips_the_file(ns, tmp_path, monkeypatch):
    import base64, re
    monkeypatch.setitem(ns.build_report.__globals__, "REPORT_DIR", tmp_path)
    r = ns.build_report("C")
    html = ns.report_download_html(r["path"])
    name = Path(r["path"]).name
    m = re.search(r"href='data:text/markdown;base64,([A-Za-z0-9+/=]+)'", html)
    assert f"download='{name}'" in html and m
    assert base64.b64decode(m.group(1)).decode() == Path(r["path"]).read_text()          # the link carries the exact report


def test_colab_download_helper_failure_is_explained_not_raised(ns, tmp_path, capsys):
    p = tmp_path / "x.md"
    p.write_text("hi")
    ns.download_report(str(p))                         # google.colab is not installed here: must not raise
    assert ns.download_report.__globals__["download_out"] is not None


def test_chat_job_bubble_contains_a_download_link(ns, tmp_path, monkeypatch):
    g = ns.chat_send.__globals__
    monkeypatch.setitem(ns.build_report.__globals__, "REPORT_DIR", tmp_path)
    ns.chat_clear()
    g["chat_mode"].value = "Job"
    g["chat_input"].value = "Prepare a recovery plan for Site C and add 3 night technicians"
    ns.chat_send()
    g["chat_mode"].value = "Ask"
    assert "data:text/markdown;base64," in g["chat_view"].value and "download=" in g["chat_view"].value
    assert "data:text/markdown;base64," not in g["CHAT"]["messages"][-1]["text"]           # the link is separate from the escaped text
