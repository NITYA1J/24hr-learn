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
