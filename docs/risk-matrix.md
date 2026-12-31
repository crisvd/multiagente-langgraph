# Risk matrix

Likelihood and impact are my judgement for a deployment that used this design with real tools and an LLM-backed Synthesizer. "Status" says what the repository already does about it.

| ID | Risk | L | I | Mitigation in this repo | Status |
|---|---|---|---|---|---|
| R1 | **Abandoned hung threads accumulate** under a sustained outage (a timed-out call cannot be killed) | M | M | Bounded attempts per worker; threads end on their own | Open: use client-side timeouts or a separate process in production |
| R2 | **The Judge passes a well-cited but wrong argument.** It checks structure, not reasoning, and compares each claim's value, not its wording | M | H | Recommendation is recomputed from the rule and compared; values are compared with evidence | Partly mitigated; a semantic judge is not built |
| R3 | **The overclaim rate in the results is injected**, not measured, so "0% silent wrong" is not a claim about real models | H | M | Stated in README and RESULTS; the auditor is independent | Documented limit |
| R4 | **A tool returns well-formed wrong facts** (stale or corrupted upstream). Schema validation passes, the Judge trusts it | M | H | None beyond schema validation | Open: needs source checksums, cross-source checks or anomaly rules |
| R5 | **Stale cache has no maximum age.** A 95-day-old price is used (and labelled) | M | M | Labelled `[DESACTUALIZADO: N días]`; Judge enforces the label; run is `degraded` | Open: add `max_cache_age_days` with a policy owner |
| R6 | **Checkpoint file holds business data** (questions, evidence, drafts) in plain SQLite | M | M | One thread per question | Open: retention, access control, encryption |
| R7 | **Resume re-runs the node that was in flight.** A side-effecting node (send an email) could repeat | M | H | In this repo nodes are pure; the test shows finished workers are not re-called | Documented: side-effecting nodes need idempotency keys |
| R8 | **Correlated failures** (a provider incident takes down several tools at once) are modelled only per dimension | M | M | Outage mode shows isolation + disclosure working; the all-down case escalates | Partly covered |
| R9 | **Escalation storm**: at a high fault rate many runs escalate and a human queue overflows (14% at 50% faults) | L | M | Escalation carries the evidence gathered; it is a deliberate safe state | Open: needs queue sizing and an alert on the escalation rate |
| R10 | **Cost grows with revisions and retries** (mean 4.4 to 8.4 tool calls per run in the tests; each LLM draft would be a model call) | M | M | `attempts` and `max_rounds` bound the worst case | Open: a per-run budget |
| R11 | **Planner fallback hides a Planner outage**: every question silently becomes a full 4-dimension analysis | M | L | `planner_fallback` event in every trace | Open: alert on its rate |
| R12 | **Synthetic data**: vendors, amounts and thresholds are invented | H | L | Declared in `data/vendors.json` and the README | Documented |
| R13 | **A decision aid read as a decision.** The recommendation could be followed without review | M | H | Every answer ends "apoya una decisión; no la reemplaza"; escalation to a person exists | Partly mitigated: needs a named approver in a real process |
