# Configuration

Everything that changes behaviour. "Demo" values are what the examples and tests use; "production" values are what a real deployment would start from.

## `Config` (`resilience.py`)

| Field | Default | Demo/eval | What it does | Safe to change? |
|---|---:|---:|---|---|
| `attempts` | 3 | 3 | Live-source attempts per worker. | 1 disables retries. Above 5 mostly adds latency. |
| `timeout_s` | 1.0 | 0.03-0.2 | How long to wait for ONE attempt. | Set it from the tool's real p99, not from a guess. Too low turns slow replies into failures. |
| `backoff_s` | 0.1 | 0.0-0.05 | Wait before retry n is `backoff_s * 2**(n-1)`. | Against a rate-limited API make it larger; with 0 you hammer a service that is already struggling. |
| `use_fallback` | True | True | Use the cached copy when the live source is exhausted (market only). | Switching it off makes the market dimension `unavailable` instead of `stale`. |
| `isolate` | True | True (False only in config A) | A failed worker degrades the answer instead of aborting the run. | **Do not switch off in production.** It exists to measure what isolation buys. |
| `use_judge` | True | True (False in B-D) | Verify the draft before release. | **Do not switch off in production.** Without it an invented claim is delivered. |
| `max_rounds` | 3 | 3 | Drafts the Synthesizer may produce before the case is escalated. | 1 means "no revision": any rejection escalates. |

**Worst-case latency of one worker** (workers run in parallel, so this is also roughly the run's worst case before drafting):
`attempts * timeout_s + backoff_s * (2**(attempts-1) - 1) + timeout_s` (the last term only for `market`, which has a fallback).
With the defaults: 3 x 1.0 + 0.1 x 3 + 1.0 = **4.3 s**. A test (`test_worst_case_latency_matches_the_documented_formula`) checks the formula.
Each Judge revision adds a draft, which here costs microseconds; with an LLM Synthesizer it would be a model call.

## `FaultPlan` (`faults.py`)

Call sites: `<dimension>:primary`, `<dimension>:cache`, `planner`, `synth`. Faults: `timeout`, `crash`, `garbage`, `slow`, `overclaim` (synth only). A `None` entry means "behave normally". Each call consumes one entry.

| Parameter | Default | Meaning |
|---|---:|---|
| `hang_s` | 0.5 | How long a `timeout` fault sleeps. It must be larger than `Config.timeout_s` or the call is not a timeout. |
| `slow_s` | 0.02 | How long a `slow` fault sleeps. It must be SMALLER than `timeout_s`: a slow reply is not a failure. |

`random_plan(seed, rate, ...)`: independent faults at `rate` per call. `outage_plan(seed, rate, ...)`: a dimension down for the whole run.

CLI form: `--faults "market:primary=timeout,crash;contract:primary=crash;synth=overclaim"` (`ok` or empty = normal call).

## Data (`data/vendors.json`)

Synthetic. `today` is pinned to `2026-12-04` so results do not change with the calendar. Each vendor has contract terms, 12 monthly spend values, incidents (minutes down) and market data with a cached copy and its age. Adding a vendor needs only a new entry with aliases.

## Decision rule (`tools.decide`)

Issues: SLA breached (+1), price more than 10% above market (+1), more than 25% above (+1 more). 0 issues -> RENOVAR, 1-2 -> RENEGOCIAR, 3 -> NO RENOVAR. A closed notice window does not change the decision; it is added as a caveat. These thresholds are illustrative: a real owner of the vendor relationship should set them.

## Checkpointing

`make_checkpointer(path)` returns a LangGraph `SqliteSaver`. One question = one `thread_id` (a new unique one unless you pass it; `Report.thread_id` returns it, for resuming). `run(..., resume=True)` continues from the last saved superstep. The file contains the whole run state (questions, evidence, drafts): treat it as business data (retention, access, encryption).

## Evaluation (`python -m multiagente evals`)

`--n` runs per configuration and fault rate (default 200, about 3 minutes). `FAST` timeouts (0.03 s) are used only so the evaluation finishes quickly; the logic is identical with real timeouts. Regenerates `reports/RESULTS.md` and `reports/results.json`.
