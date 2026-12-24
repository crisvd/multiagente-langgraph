"""How one worker survives a bad day. Every mechanism is a switch in `Config`, so evals.py can measure what each one buys.

    1. per-attempt TIMEOUT      a hung tool cannot hang the run (we stop waiting; the thread cannot be killed)
    2. output VALIDATION        a reply that does not match the contract is a failed attempt, not a result
    3. RETRY with backoff       transient failures (a 503, one slow reply) usually pass on the second try
    4. FALLBACK to a cached copy if the live source stays down, use a stale copy and SAY it is stale (market only)
    5. ISOLATION                a worker that finally fails reports "unavailable" instead of raising, so its siblings'
                                work is kept and the answer can disclose the gap
    (6. the Judge and the checkpointer live in graph.py)

Why retries are inside the node and not LangGraph's RetryPolicy: when a node raises, LangGraph discards that attempt's
writes and runs the node again, so nothing recorded about the failed attempt survives. Here every attempt leaves an
event in the trace, which is the whole point of showing "what happened and how the system recovered".
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass

from . import tools


@dataclass(frozen=True)
class Config:
    attempts: int = 3            # live-source attempts per worker
    timeout_s: float = 1.0       # how long to wait for ONE attempt
    backoff_s: float = 0.1       # wait before retry n is backoff_s * 2**(n-1)
    use_fallback: bool = True    # try the cached copy when the live source is exhausted
    isolate: bool = True         # a failed worker degrades the answer instead of aborting the run
    use_judge: bool = True       # verify the draft before releasing it
    max_rounds: int = 3          # drafts the Synthesizer may produce (1 + up to 2 revisions) before escalating

    def validate(self) -> "Config":
        if self.attempts < 1 or self.max_rounds < 1:
            raise ValueError("attempts and max_rounds must be >= 1")
        if self.timeout_s <= 0 or self.backoff_s < 0:
            raise ValueError("timeout_s must be > 0 and backoff_s >= 0")
        return self


class InvalidOutput(ValueError):
    pass


class ToolError(RuntimeError):
    pass


class WorkerFailed(RuntimeError):
    """Raised only when isolation is off (the 'naive' configuration used as the baseline in evals.py)."""


def validate_result(out, dimension: str) -> None:
    if not isinstance(out, dict) or not isinstance(out.get("facts"), list) or not out["facts"]:
        raise InvalidOutput("no facts")
    seen = set()
    for f in out["facts"]:
        if not (isinstance(f, dict) and isinstance(f.get("id"), str) and isinstance(f.get("text"), str) and "value" in f):
            raise InvalidOutput("malformed fact")
        if not f["id"].startswith(dimension + ".") or f["id"] in seen:
            raise InvalidOutput(f"unexpected or duplicate fact id {f['id']!r}")
        seen.add(f["id"])


def call_with_timeout(fn, timeout_s: float):
    ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-call")
    try:
        return ex.submit(fn).result(timeout=timeout_s)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)   # we stop WAITING; a hung call finishes (or not) on its own


def invoke_tool(dimension: str, source: str, vendor: str, faults, cfg: Config) -> dict:
    """The tool call plus whatever fault the plan says this call suffers."""
    fault = faults.take(f"{dimension}:{source}")
    if fault == "timeout":
        time.sleep(faults.hang_s)
    elif fault == "crash":
        raise ToolError(f"{dimension}: upstream error 503")
    elif fault == "slow":
        time.sleep(faults.slow_s)
    out = tools.fetch(dimension, vendor, source=source)
    if fault == "garbage":
        out = {"dimension": dimension, "facts": "<html>maintenance page</html>"}
    return out


def run_worker(task: dict, vendor: str, cfg: Config, faults, sleep=time.sleep) -> tuple[dict, list[dict]]:
    """Execute one task. Returns (result, events). The result is never an exception unless cfg.isolate is False."""
    dim = task["dimension"]
    events: list[dict] = []

    def ev(kind: str, **kw):
        events.append({"t": time.monotonic(), "node": f"worker:{dim}", "kind": kind, **kw})

    stages = [("primary", cfg.attempts)]
    if cfg.use_fallback and dim in tools.FALLBACK_DIMENSIONS:
        stages.append(("cache", 1))
    total, last_error = 0, None
    for source, n in stages:
        for attempt in range(1, n + 1):
            total += 1
            try:
                out = call_with_timeout(lambda: invoke_tool(dim, source, vendor, faults, cfg), cfg.timeout_s)
                validate_result(out, dim)
            except FutureTimeout:
                last_error = f"timeout after {cfg.timeout_s}s"
                ev("attempt_timeout", source=source, attempt=attempt)
            except InvalidOutput as ex:
                last_error = f"invalid output: {ex}"
                ev("attempt_invalid", source=source, attempt=attempt, error=str(ex))
            except Exception as ex:  # noqa: BLE001  any tool failure is the same to the orchestrator
                last_error = f"{type(ex).__name__}: {ex}"
                ev("attempt_error", source=source, attempt=attempt, error=str(ex))
            else:
                stale = source == "cache"
                ev("fallback_used" if stale else "attempt_ok", source=source, attempt=attempt,
                   **({"age_days": out.get("age_days")} if stale else {}))
                return ({"task_id": task["task_id"], "dimension": dim, "status": "stale" if stale else "ok",
                         "source": source, "attempts": total, "facts": out["facts"], "error": None,
                         "age_days": out.get("age_days")}, events)
            if attempt < n:
                wait = cfg.backoff_s * 2 ** (attempt - 1)
                ev("retry_wait", seconds=wait)
                sleep(wait)
    ev("worker_unavailable", error=last_error)
    if not cfg.isolate:
        raise WorkerFailed(f"{dim}: {last_error}")
    return ({"task_id": task["task_id"], "dimension": dim, "status": "unavailable", "source": None, "attempts": total,
             "facts": [], "error": last_error, "age_days": None}, events)
