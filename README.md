# multiagente-langgraph

A **Planner → parallel Workers → Judge** pipeline on LangGraph, built to answer one question: *what happens when an agent fails?*
Every failure is injected on purpose, every recovery is logged in a trace, and every claim in every delivered answer is graded by an auditor that does not trust the pipeline.

> Spanish summary: [README.es.md](README.es.md). Raw numbers: [reports/RESULTS.md](reports/RESULTS.md).

## The task

*"Should we renew with this vendor?"* needs four independent analyses of synthetic vendor data (contract terms, spend, reliability against the SLA, market price). A **Planner** splits the question, one **Worker** per analysis runs **in parallel**, a **Synthesizer** writes an answer in which every claim cites a fact id, and a **Judge** verifies the draft before it is released.

```
START -> planner --(one Send per task)--> worker x N (parallel) --> synthesize --> judge --+-- pass ------> finish
             |                                                          ^                 +-- revise -----+ (bounded loop)
             +-- empty plan -----------------------------------------------> finish        +-- escalate --> escalate (a person)
```

The roles are **deterministic rule-based functions, not language models**: no cost, reproducible runs. What this repository demonstrates is the orchestration (fan-out, recovery, verification, checkpointing), not model quality. Each role is a plain function with a narrow contract, so an LLM-backed version can replace it without touching the graph.

## How the system recovers

| Failure | What happens | Where |
|---|---|---|
| A tool call **hangs** | the worker stops waiting after `timeout_s`, retries | `resilience.py` |
| A tool **crashes** (503) or returns **garbage** | the reply is validated; a bad one is a failed attempt, retried with exponential backoff | `resilience.py` |
| The live market source **stays down** | falls back to a cached copy and marks every claim from it `[DESACTUALIZADO: N días]` | `resilience.py`, `agents.py` |
| A worker is **finally unavailable** | it reports `unavailable` instead of raising; its siblings' work is kept; the answer says what is missing and withholds the recommendation | `resilience.py`, `agents.py` |
| The **Planner** fails | falls back to a static plan that analyses everything (wasteful, never wrong) | `graph.py` |
| The **Synthesizer** invents a claim or decides on incomplete data | the Judge rejects the draft; it is rebuilt (max 3 drafts); if it still fails, **escalate to a person** with the evidence gathered | `agents.py`, `graph.py` |
| **Nothing** usable was gathered | escalate immediately (revising cannot help) | `agents.py` |
| The **process dies** mid-run | resume from the SQLite checkpoint; the workers that already finished are **not called again** | `service.py`, `tests/` |

Try it (Windows/Linux, Python 3.10+):

```bash
git clone https://github.com/crisvd/multiagente-langgraph && cd multiagente-langgraph
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m multiagente ask "¿Conviene renovar con Nube Andes?" --trace
python -m multiagente ask "¿Conviene renovar con Nube Andes?" --faults "market:primary=timeout,crash,garbage;contract:primary=crash;synth=overclaim" --trace
python -m multiagente crash-demo
```

The second command prints the timeline: the contract worker retries after a 503, the market worker burns three attempts (timeout, 503, malformed reply) and falls back to the stale cache, the Synthesizer's first draft contains an unsupported claim, the Judge rejects it, the second draft passes, and the answer is released as `degraded` with the stale data marked.

## What was measured

All numbers come from `python -m multiagente evals` (reproducible; faults are seeded).

**19 hand-written scenarios, outcome predicted before running: 19/19 behave as predicted** (one prediction had an arithmetic error, S06, and was corrected; see [DECISIONS](docs/DECISIONS.md)).

**Random faults, 200 runs per cell, five configurations that switch each mechanism on** (`silent wrong` = an answer was delivered that the independent auditor found false or unsupported):

| 30% of calls fail on their own | crashed | silent wrong | correct recommendation delivered |
|---|---:|---:|---:|
| A naive (no recovery) | 81% | 4% | 14% |
| B + isolation of failed workers | 0% | 30% | 14% |
| C + retries | 0% | 30% | 64% |
| D + cached fallback | 0% | 30% | 64% |
| E + Judge (full system) | 0% | **0%** | **90%** (3% escalated to a person) |

| 30%: a dimension is DOWN for the whole run | crashed | silent wrong | correct recommendation delivered |
|---|---:|---:|---:|
| A naive | 76% | 0% | 24% |
| B + isolation | 0% | 0% | 24% |
| C + retries | 0% | 0% | 24% |
| D + fallback | 0% | 0% | 30% |
| E + Judge | 0% | 0% | 30% |

What the ablation says:

* **Isolation matters most.** Without it one dead worker kills the run (33% to 96% of runs crashed, depending on the fault rate). It also turns crashes into *disclosed gaps*.
* **The Judge is what removes false answers**, and only it: B, C and D deliver an invented claim as often as the Synthesizer produces one.
* **Retries help only against independent, transient faults.** Against a correlated outage (a service that is down) they add tool calls and nothing else. The first table flatters them; the second is closer to a real outage.
* **The cached fallback adds little** here (+6 points at 30% outage), because only one of four dimensions has a cache.
* **Parallel fan-out:** four 0.15 s lookups take 0.16 s through the graph instead of 0.6 s one after another (3.8x).

## What this does NOT prove

* The Synthesizer's invented claims are **injected** at the same rate as other faults. The tables show what each mechanism catches, not how often a real language model hallucinates.
* The Judge checks **structure** (every claim cites existing evidence, values match, gaps are disclosed, the recommendation follows the rule). The value it compares is the claim's `value` field, not its wording: a sentence that contradicts its own correct value ("meets the SLA" over a breach) passes both the Judge and the auditor, so an LLM-written Synthesizer would need a check on the text too. It cannot tell whether a correct-looking sentence is a good argument, and it trusts the tools: a tool that returns well-formed **wrong** facts passes everything (risk R4 in [docs/risk-matrix.md](docs/risk-matrix.md)).
* The data is synthetic; the vendors do not exist. The recommendation rule is a demonstration, not procurement advice.
* One process, one machine. No distributed workers, no rate limiting, no real network.
* 200 runs per cell: each percentage has a 95% interval of about ±6 points near 30%. All configurations use the same seeds, so the gaps between rows are tighter than that, but a small one (D vs C: 6 points) is suggestive, not established.

## Layout

```
multiagente/   tools.py       the four lookups + the decision rule
               faults.py      fault injection (deterministic, seeded, thread-safe)
               resilience.py  timeout, validation, retry, fallback, isolation
               agents.py      Planner, Synthesizer, Judge (deterministic)
               graph.py       the LangGraph StateGraph (Send fan-out, reducers, bounded loop)
               service.py     run / resume, SQLite checkpointer
               evals.py       scenarios + chaos ablation + independent auditor
               trace.py       events -> readable timeline
tests/         63 tests (incl. one per Judge check, crash/resume, and mutation-checked)
docs/          DECISIONS, CONFIGURATION, enterprise-qa, risk-matrix
reports/       RESULTS.md, results.json (generated)
```

```bash
python -m unittest discover -s tests -v     # 63 tests, ~40 s
python -m multiagente scenarios             # exit 1 if any scenario deviates from its prediction
python -m multiagente evals --n 200         # rewrites reports/
```

How AI was used in this repository: [AI-USAGE.md](AI-USAGE.md). Licence: MIT.
