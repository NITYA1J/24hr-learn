"""AutoFleet A1 dashboard (Block 10): KPI panels + a chat with the agent, in your browser.

Run:   python app.py            (opens http://127.0.0.1:7860)
       python app.py --share    (temporary public link, e.g. from Colab; anyone with the link can use it)

The KPI panels and alerts are computed directly from the tool library (no model needed).
The chat uses the same tool-calling agent as the notebook; pick Gemini / Kimi / a local model / offline demo in
"Model settings". API keys are typed into a password box, kept only in memory, and never written to disk.
"""
from __future__ import annotations
import argparse, json, os, sys
from pathlib import Path

import gradio as gr
import pandas as pd

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
from agent.loop import OpenAICompatBackend, ScriptedBackend, run_agent  # noqa: E402
from tools import kpis  # noqa: E402

QUESTIONS = [json.loads(l) for l in (ROOT / "eval" / "questions.jsonl").read_text().splitlines()]
SITES = ["All sites", "A", "B", "C", "D", "E"]
OFFLINE = "Offline demo (no model)"
# provider: (OpenAI-compatible base url, env vars that may hold the key, default model)
PROVIDERS = {
    "Gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", ["GEMINI_API_KEY", "GOOGLE_API_KEY"], "gemini-3.5-flash"),
    "Kimi (Moonshot)": ("https://api.moonshot.ai/v1", ["MOONSHOT_API_KEY", "KIMI_API_KEY"], ""),
    "Local (Ollama)": ("http://localhost:11434/v1", [], "qwen3:4b"),
    OFFLINE: ("", [], ""),
}
EXAMPLES = [q["question"] for q in QUESTIONS if q["id"] in ("q19", "q20", "q21", "q22", "q18", "q10", "q30")]


# ----------------------------------------------------------------------------- KPI panels (no model involved)
def kpi_view(site: str):
    s = None if site in (None, "All sites") else site
    fr = kpis.fleet_readiness(site=s)
    row = fr["sites"][0] if s else fr["fleet"]
    icon = "✅" if row["gap_pts"] >= 0 else "⚠️"
    head = (f"### {icon} {'Site ' + s if s else 'Fleet'} readiness: **{row['readiness_pct']:.1f}%** "
            f"(target {row['target_pct']:.0f}%, {row['gap_pts']:+.1f} pts)")

    sites = pd.DataFrame(kpis.fleet_readiness()["sites"])
    sites["status"] = sites.gap_pts.map(lambda g: "on target" if g >= 0 else "below target")

    tr = kpis.readiness_trend()
    trend = pd.DataFrame([{"week": f"W{i + 1}", "region": r, "readiness_pct": v}
                          for r, d in tr.items() for i, v in enumerate(d["weekly_readiness_pct"])])

    bn = pd.DataFrame(kpis.top_bottlenecks(n=5, site=s)["top"])[["category", "readiness_points_lost", "share_of_downtime_pct"]]
    bn.columns = ["cause", "points lost", "% of downtime"]

    rows = []
    for x in ([s] if s else list("ABCDE")):
        b = kpis.backlog_aging(x)
        rows.append({"site": x, "open_now": b["open_work_orders"], "0-2d": b["buckets"]["0-2_days"],
                     "3-5d": b["buckets"]["3-5_days"], "6+d": b["buckets"]["6+_days"],
                     "avg age (days)": b["mean_age_days_avg_daily"]})
    return head, sites, trend, bn, pd.DataFrame(rows), alerts_md()


def alerts_md() -> str:
    """Rule-based findings straight from the tools (fleet-wide, independent of the site filter)."""
    out = []
    fr = kpis.fleet_readiness()
    for r in sorted(fr["sites"], key=lambda r: r["gap_pts"]):
        if r["gap_pts"] < 0:
            out.append(f"- ⚠️ **Site {r['site']}** is {abs(r['gap_pts']):.1f} pts below target ({r['readiness_pct']:.1f}%).")
    for reg, d in kpis.readiness_trend().items():
        if reg != "fleet" and d["slope_pts_per_week"] < -0.5:
            out.append(f"- 📉 **Region {reg[1:]}** readiness is falling {abs(d['slope_pts_per_week']):.1f} pts/week.")
    top = kpis.top_bottlenecks(n=1)["top"][0]
    out.append(f"- 🔧 Biggest cause: **{top['category']}**, {top['share_of_downtime_pct']:.0f}% of downtime "
               f"({top['readiness_points_lost']:.1f} readiness pts).")
    ages = {s: kpis.backlog_aging(s)["mean_age_days_avg_daily"] for s in "ABCDE"}
    for s, a in ages.items():
        others = [v for k, v in ages.items() if k != s]
        typical = sum(others) / len(others)
        if a >= 1.75 * typical:
            out.append(f"- ⏳ **Site {s}** backlog is aging: {a:.1f} days average, {a / typical:.1f}x the other sites ({typical:.1f}).")
    for r in kpis.technician_productivity()["rows"]:
        if r["shift"] == "night" and r["technicians"] <= 3:
            out.append(f"- 👷 **Site {r['site']}** has only {r['technicians']} night technicians "
                       f"({r['wos_per_tech_shift']:.1f} work orders per tech-shift).")
    return "\n".join(out)


# ----------------------------------------------------------------------------- the agent
def make_backend(provider: str, api_key: str, model: str, base_url: str):
    if provider == OFFLINE:
        return ScriptedBackend(QUESTIONS), "offline demo"
    url, env_vars, default_model = PROVIDERS[provider]
    url = (base_url or "").strip() or url
    key = (api_key or "").strip() or next((os.environ[v] for v in env_vars if os.environ.get(v)), "")
    model = (model or "").strip() or default_model
    if provider != "Local (Ollama)" and not key:
        raise ValueError(f"No API key for {provider}. Paste it under 'Model settings' (or choose the offline demo).")
    if not model:
        raise ValueError(f"Type a model id for {provider} under 'Model settings'.")
    return OpenAICompatBackend(model=model, base_url=url, api_key=key or None), f"{provider} / {model}"


def with_context(message: str, history: list[dict]) -> str:
    """Give the model the last couple of turns so follow-ups like 'and Site B?' make sense."""
    turns = [m for m in history if m["role"] in ("user", "assistant")][-4:]
    if not turns:
        return message
    ctx = "\n".join(f"{m['role'].capitalize()}: {str(m['content'])[:600]}" for m in turns)
    return f"Conversation so far:\n{ctx}\n\nNew question: {message}"


def ask(message, history, provider, api_key, model, base_url):
    history = list(history or [])
    if not (message or "").strip():
        return history, "", {}, ""
    history.append({"role": "user", "content": message})
    trace, status = [], ""
    try:
        backend, label = make_backend(provider, api_key, model, base_url)
        q = message if provider == OFFLINE else with_context(message, history[:-1])
        result = run_agent(q, backend)
        answer = result["answer"] or "_The model returned no answer. Try again or pick another model._"
        trace = result["tool_calls"]
        status = f"Answered by **{label}** using {len(trace)} tool call(s): " + ", ".join(c["name"] for c in trace)
        if provider == OFFLINE and not trace and "can't answer" in answer:
            answer += "\n\n_(Offline demo only knows the example questions. Choose a model in Model settings for free-form questions.)_"
    except Exception as e:  # show the problem in the chat instead of crashing the app
        answer = f"⚠️ **{type(e).__name__}:** {e}"
    history.append({"role": "assistant", "content": answer})
    return history, "", {"tool_calls": trace}, status


# ----------------------------------------------------------------------------- UI
def build_ui() -> gr.Blocks:
    with gr.Blocks(title="AutoFleet A1") as demo:
        gr.Markdown("# 🚕 AutoFleet A1: Fleet Service Intelligence\n"
                    "Live KPIs on the left (computed from the data). Ask the agent on the right: it answers only with numbers returned by its tools.")
        with gr.Row():
            with gr.Column(scale=5):
                site = gr.Dropdown(SITES, value="All sites", label="Site filter (headline, bottlenecks, backlog)")
                headline = gr.Markdown()
                alerts = gr.Markdown(label="Alerts")
                bar = gr.BarPlot(x="site", y="readiness_pct", color="status", title="Readiness by site (%)", y_title="readiness %",
                                 y_lim=[70, 100], color_map={"on target": "#2e8b57", "below target": "#d9534f"}, height=260)
                line = gr.LinePlot(x="week", y="readiness_pct", color="region", title="Weekly readiness by region (%)", height=260)
                gr.Markdown("**Top causes of lost readiness**")
                bn = gr.Dataframe(interactive=False)
                gr.Markdown("**Open backlog by age**")
                backlog = gr.Dataframe(interactive=False)
            with gr.Column(scale=6):
                chat = gr.Chatbot(height=460, placeholder="Ask about readiness, causes, trends, staffing, parts...")
                status = gr.Markdown()
                with gr.Row():
                    msg = gr.Textbox(placeholder="Type a question and press Enter", show_label=False, scale=6, autofocus=True)
                    send = gr.Button("Ask", variant="primary", scale=1)
                gr.Examples(examples=[[q] for q in EXAMPLES], inputs=msg, label="Example questions")
                with gr.Accordion("Model settings", open=True):
                    provider = gr.Dropdown(list(PROVIDERS), value=OFFLINE, label="Model provider")
                    api_key = gr.Textbox(type="password", label="API key (kept in memory only; or set GEMINI_API_KEY etc. before starting)")
                    model = gr.Textbox(label="Model id", placeholder="gemini-3.5-flash")
                    base_url = gr.Textbox(label="Base URL (advanced, optional)")
                with gr.Accordion("Tool calls for the last answer (what the agent actually used)", open=False):
                    trace = gr.JSON()
                clear = gr.Button("Clear chat")

        def on_provider(p):
            url, _, default = PROVIDERS[p]
            return gr.update(value=default, placeholder=default or "model id (see provider docs)"), gr.update(value="", placeholder=url)

        outs = [headline, bar, line, bn, backlog, alerts]
        def refresh(s):
            return kpi_view(s)   # head, sites, trend, bottlenecks, backlog, alerts (same order as outs)

        demo.load(refresh, site, outs)
        site.change(refresh, site, outs)
        provider.change(on_provider, provider, [model, base_url])
        inputs = [msg, chat, provider, api_key, model, base_url]
        send.click(ask, inputs, [chat, msg, trace, status])
        msg.submit(ask, inputs, [chat, msg, trace, status])
        clear.click(lambda: ([], "", {}, ""), None, [chat, msg, trace, status])
    return demo


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=7860)
    ap.add_argument("--share", action="store_true", help="create a temporary public link")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    build_ui().launch(server_name="127.0.0.1", server_port=a.port, share=a.share, inbrowser=not a.no_browser)
