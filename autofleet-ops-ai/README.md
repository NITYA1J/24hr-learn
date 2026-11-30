# AutoFleet Ops AI: Fleet Service Intelligence assistant

A domain-specific AI assistant for robotaxi fleet operations, built as **one self-contained Google Colab notebook**
(`AutoFleet_Ops_AI.ipynb`): no repo, ZIP or uploaded files needed.

It answers *"What is preventing our fleet from meeting its readiness target, and which actions should we prioritize?"*
with numbers from validated pandas tools, ranks bottlenecks by readiness points lost, and recommends actions from mock playbooks.

## Run it
1. Upload `AutoFleet_Ops_AI.ipynb` to https://colab.research.google.com (File, Upload notebook).
2. **Runtime, Change runtime type, T4 GPU.**
3. **Runtime, Run all.** The first model load downloads about 8 GB (Qwen3-4B) and takes a few minutes.
4. Optional Gemini fallback or comparison: add a Colab Secret (key icon, left sidebar) named `GEMINI_API_KEY`
   (also accepted: `GOOGLE_API_KEY`, `DSAkey`) and switch on notebook access. In section 10 set `EVAL_BACKENDS = ["qwen", "gemini"]` to compare.

No GPU? `BACKEND_NAME = "auto"` falls back to Gemini (if a key exists) or an offline mock (plumbing test only, not a model score).

## What is in the notebook
| # | Section | Maps to your proposal |
|---|---|---|
| 1-2 | Schema, KPI definitions, synthetic data with 5 planted problems and an answer key | Q6 data; Q2 problem |
| 3 | 7 KPI tools (readiness, cycle time, backlog aging, productivity, bottlenecks, trend) + validation against the answer key | Q5 functions 2 and 3 |
| 4 | 12 mock playbooks + TF-IDF retrieval | Q5 function 4 |
| 4a | **Embeddings**: `BAAI/bge-small-en-v1.5` (sentence-transformers) + FAISS/numpy cosine index, with automatic TF-IDF fallback and a retrieval comparison table | RAG |
| 4b | Job tools: `what_if`, `prioritize_backlog`, `build_report`, `propose_action` (proposals only queue for human approval) | agent that does jobs |
| 5 | 30-question evaluation set and scorer (tool choice, numeric accuracy, refusals, hallucination flag) | evaluation |
| 6-7 | System prompt with guardrails, tool-calling loop, backends (Qwen3-4B via Transformers, Gemini, offline mock) | Q4 model |
| 8 | The central question with an automatic four-part check | Q2 |
| 9 | Guardrail demos: out-of-scope refusal, unknown site, dates outside the data, human-review line | Q6 guardrail |
| 10 | Evaluation run and model comparison table | evaluation |
| 11 | Dashboard with 5 tabs: KPIs and charts, chat, **give the agent a job** (with Approvals panel), **agent monitor** (live status, health check), evaluation | UI |
| 12 | **Small chat window**: message bubbles, follow-up memory, Ask/Job modes, shares the monitor and Approvals panel | UI |
| 13 | Limitations and next steps | |

## What has and has not been tested
- **Tested (10 automated tests, offline):** the data generator and all five planted truths, the KPI tools and their
  data-coverage warnings, tool specs, the tool-calling loop, the scorer, Qwen output parsing and message conversion,
  Gemini message handling (thought signatures, empty ids, rate-limit retry), and the guardrail checks against both
  well-behaved and misbehaving fake models.
- **Embeddings:** the retrieval plumbing (index, bge query prefix, FAISS and numpy paths, fallback) is tested with a stand-in embedder. The real bge-small model and its retrieval accuracy have not been run; the notebook prints a TF-IDF vs bge-small table when you run it in Colab (TF-IDF baseline on the 12 paraphrased queries: 66.7% top-1, 83.3% top-2).
- **Job mode:** tested offline (what-if model sanity, report file, approval queue, call limit, failure handling, the full flow with a demo backend). A real model planning multi-step jobs has not been run yet.
- **Not yet run:** the live Qwen3-4B generation (needs a GPU and the model download) and the live Gemini calls.
  Results from those runs must be recorded after running the notebook in Colab.

## Results (fill in after running in Colab)
| Model | tool choice % | numeric % | refusal % | hallucination % |
|---|---|---|---|---|
| Qwen3-4B | | | | |
| Gemini | | | | |

Run the tests locally: `pip install pandas numpy pydantic pytest` then
`AUTOFLEET_SKIP_INSTALL=1 python -m pytest -q` from this folder.
