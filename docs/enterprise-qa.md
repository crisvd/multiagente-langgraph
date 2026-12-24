# Questions a company will ask

Short answers, with where to verify each one. "Not done" is an answer.

**What happens when one agent times out?** The worker stops waiting after `timeout_s`, retries with exponential backoff, validates every reply, and if the live source stays down either falls back to a cache (marked stale) or reports itself unavailable. The other workers are unaffected and the answer discloses the gap. Scenarios S02-S09; trace via `--trace`.

**Can it give a wrong answer without anyone noticing?** With the Judge off, yes: an invented claim reaches the user as often as the Synthesizer produces one (30% in the 30%-fault table). With the Judge on, none of the 1,200 random runs of the full pipeline (6 cells of 200) delivered a false answer (`reports/RESULTS.md`). That is measured against injected faults and an independent auditor, not against a real model. A tool that returns well-formed wrong data would still pass (R4).

**What is the worst-case latency?** `attempts x timeout + backoff x (2^(attempts-1) - 1) + timeout (fallback)` per worker, workers in parallel: 4.3 s with the defaults. Each Judge revision adds a draft. Checked by a test (`docs/CONFIGURATION.md`).

**What does it cost?** Zero here (no model, no network). With real tools the count is 4 to 8.4 calls per run in the measurements; with an LLM Synthesizer each draft is a model call and `max_rounds` bounds it. A per-run budget is not built (R10).

**Who is accountable for a recommendation?** The person who acts on it, not the system: every answer is labelled a decision aid. When the system cannot produce a verifiable answer it escalates to a person with the evidence so far. A real deployment needs a named approver (R13).

**How do we audit what it did?** Every attempt, retry, fallback, draft and verdict is an event (`trace.py`), and the LangGraph checkpoint stores the full state of each step. Retention and access control for that data are not built (R6).

**What is the kill switch?** `Config`: `max_rounds=1` and `attempts=1` shrink it; there is no global off switch, because the system makes no changes in the world (read-only). If the Synthesizer became an LLM, a switch to the deterministic version is one function.

**What if the process crashes?** `run(resume=True)` continues from the last checkpoint and does not call the finished workers again (`CheckpointTests`, `python -m multiagente crash-demo`). A node with side effects would need idempotency (R7).

**How do you know the tests test anything?** Four mechanisms were broken on purpose in a copy (validation off, Judge ignoring premature recommendations, staleness flag off, unbounded revision loop) and the suite failed each time. The suite includes one test per Judge check and invariants over random faults.

**Why LangGraph?** `Send` gives parallel fan-out with merged results, conditional edges give the bounded revision loop, and the checkpointer gives resume. Retries are *not* LangGraph's, on purpose: `RetryPolicy` discards the trace of a failed attempt (`docs/DECISIONS.md` section 2, verified by a test). For a strictly linear flow I found the framework did not simplify anything ([soporte-langgraph](https://github.com/crisvd/soporte-langgraph)); here the fan-out and the loop are what justify it.

**Is the data real?** No. Vendors, prices and incidents are synthetic (`data/vendors.json`). The decision thresholds are illustrative and should be owned by whoever manages the vendor.

**What would you do next?** A maximum cache age (R5), cross-checks for wrong-but-valid tool data (R4), an LLM-backed Synthesizer evaluated against the same auditor, a per-run budget (R10), and alerts on the planner-fallback and escalation rates (R9, R11).
