# Design decisions and what the measurements showed

## 1. The agents are deterministic functions, not language models
No cost, no network, reproducible runs, and the failures under study (timeouts, crashes, malformed replies, an invented claim) can be injected exactly. The price is that this repository says nothing about how often a real model overclaims; that rate is a parameter here (`synth=overclaim`), not a measurement. Each role is a function with a narrow contract (`plan_question`, `compose`, `judge`), so an LLM-backed version can replace one without touching the graph, and the Judge's checks stay in place around it.

## 2. Retries live INSIDE the worker node, not in LangGraph's `RetryPolicy`
`RetryPolicy` re-runs a node that raised. A node that raised returned nothing, so **the failed attempt leaves no trace in the state**. This is checked by a test (`FrameworkBehaviourTests`): the node ran twice, and the final state only contains the second attempt's event. The point of this project is to show *what happened and how it recovered*, so each attempt must leave an event. Doing the retry loop inside the node keeps every attempt, timeout and backoff in the trace. Cost: the retry logic is ours, and has its own tests.

## 3. A timeout means "stop waiting", not "stop"
Each attempt runs in a worker thread and the node waits `timeout_s` for it. A hung Python thread cannot be killed; it is abandoned and ends on its own. Under a sustained outage these threads accumulate (risk R1). For production, the call should have its own client-side timeout or run in a separate process.

## 4. Isolation is a switch, and the default is to degrade, not to abort
A worker that exhausts its attempts returns `status: unavailable` instead of raising. The graph keeps its siblings' work, the Synthesizer lists the gap, and the answer **withholds the recommendation** rather than deciding on three of four analyses. Aborting would be safer in a trivial sense and useless in practice: with a 30% fault rate it crashes 81% of the runs (table in the README).

## 5. Stale data is allowed, but it must say so
Only the market benchmark has a cached copy. If it is used, every claim from it carries `[DESACTUALIZADO: N días]`, the Judge rejects a draft that uses it without saying so, and the run is labelled `degraded`, never `complete`. There is **no maximum age**: a 95-day-old price is accepted. That is a policy gap (R5), not a decision that it is fine.

## 6. The planner's fallback is the conservative superset
If the Planner fails, the system analyses all four dimensions. It spends more tool calls than a tailored plan (scenario S11: 4 calls instead of S11b's 1 for the same question) but cannot miss what was asked. A wasteful fallback is acceptable; a wrong one is not.

## 7. The Judge is deterministic and structural, and the loop is bounded
Checks: every claim cites evidence that exists and states the value that evidence holds; stale evidence is marked; every planned dimension is answered or disclosed; nothing is claimed about a failed dimension; the recommendation exists only with all four analyses and equals the rule. Actions: pass, revise (rebuild the draft), or escalate (`no_evidence`, or `max_rounds` drafts rejected). The loop is bounded because an unbounded verification loop is an availability bug. Escalation hands a person the evidence gathered, labelled as not being an answer.

## 8. The auditor is separate from the Judge
The Judge is part of the system under test, so it cannot also be the grader. The auditor (`evals.audit`) recomputes the truth from the fault-free tools and checks every claim of every *delivered* answer (wrong value, unsupported claim, stale data misreported, gap not disclosed, premature or wrong recommendation, mislabelled status). Escalated and failed runs are not "delivered", so they are not counted as wrong answers.

## 9. Scenarios first, with the expected result written before running
`SCENARIOS` holds status, rounds and total tool calls for 19 situations. **One expectation was wrong and was corrected after running**: S06 predicted 6 tool calls; the right count is 7 (3 live attempts + 1 cache call + 3 for the other workers). It was an arithmetic slip in the prediction, not a behaviour of the system, but it is recorded here because correcting a prediction after seeing the result is exactly what this practice is meant to catch.

## 10. Two fault models, because one flatters the design
`random_plan` makes every call fail independently: retries look excellent (completion at 30%: 19% -> 92%). `outage_plan` takes a dimension down for the whole run: retries add tool calls and **no** completions (24% -> 24%). Real outages look more like the second. Reporting only the first would have overstated what retries buy.

## What the ablation showed (200 runs per cell)
* **Isolation** is the largest effect (crashes 33-96% -> 0%) and converts them into disclosed gaps.
* **The Judge** is the only mechanism that removes false answers delivered (30% -> 0% at a 30% injected overclaim rate), at a cost of up to 14% escalations at 50% faults.
* **Retries** help against independent faults only. **The cached fallback** adds 4 to 9 points of correct recommendations under outage, because only one dimension has a cache.
* The injected overclaim rate drives the "silent wrong" column; do not read it as a real model's rate.

## Bug found while building
The first draft of `evals.py` counted tool calls from the final state, which undercounts runs that crashed (their results are lost with the failed branch). Calls are now counted at the call sites (`FaultPlan.calls`), so a crashed run reports the calls it actually made. A second finding from the same table: the status column alone cannot tell "stale data used" from "no data", so the table also reports how many runs delivered a *correct recommendation*, which is where the fallback shows up.

## Not done, on purpose
* A real LLM for any role (cost; and it would make runs irreproducible).
* A maximum age for cached data (needs a policy owner).
* Distributed workers, rate limiting, a durable queue.
* A semantic Judge (LLM-as-judge). It would add coverage for reasoning errors and would itself need an evaluation.
