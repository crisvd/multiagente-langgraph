# How AI was used in this repository

This project was built in a pair-programming session with an AI assistant (Claude, Anthropic), working from the repository owner's goals; the commit history declares it with `Co-Authored-By` trailers.

**What the AI did:** proposed the design (Planner, parallel Workers, Judge, separate auditor), wrote the graph, the resilience layer, the fault injector, the evaluation and the tests, ran the measurements, and diagnosed what they showed (retries inside the node instead of `RetryPolicy`, the under-counted tool calls of crashed runs, the need for a correlated-outage model, one wrong prediction in the scenarios).

**What the owner did:** chose the project (a LangGraph multi-agent pipeline that shows how it recovers when an agent fails), the constraints (zero cost, public repository) and reviewed the results.

**What AI did NOT do here:** none of the agents is a language model. The roles are deterministic functions, so every number is reproducible and no model call was made.

**How correctness is checked, independently of who wrote the code:** the independent auditor recomputes the truth from fault-free tools; the hand-written scenarios have their expected outcome written before running; four mechanisms were broken on purpose in a copy to confirm the tests fail; and `python -m multiagente evals` regenerates every number in the README. If you are evaluating this repository, run those and ask the owner to walk through `graph.py` and `resilience.py` live.
