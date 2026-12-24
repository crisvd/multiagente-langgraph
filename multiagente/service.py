"""Run the pipeline and return a Report. One question = one LangGraph thread (thread_id), so a crashed run can be
resumed from its last checkpoint."""
from __future__ import annotations

import itertools
import sqlite3
import time
from dataclasses import dataclass, field

from langgraph.checkpoint.sqlite import SqliteSaver

from .faults import FaultPlan
from .graph import build_graph
from .resilience import Config

_ids = itertools.count(1)


@dataclass
class Report:
    status: str                       # complete | degraded | escalated | out_of_scope | failed
    answer: str
    draft: dict | None = None
    plan: list[dict] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    rounds: int = 0
    elapsed_s: float = 0.0
    error: str | None = None
    vendor: str | None = None

    @property
    def tool_attempts(self) -> int:
        return sum(r["attempts"] for r in self.results)


def make_checkpointer(path: str = ":memory:"):
    return SqliteSaver(sqlite3.connect(path, check_same_thread=False))


def _report(state: dict, elapsed: float) -> Report:
    final = state.get("final") or {}
    return Report(status=final.get("status", "failed"), answer=final.get("answer", ""), draft=final.get("draft"),
                  plan=state.get("plan", []), results=sorted(state.get("results", []), key=lambda r: r["task_id"]),
                  events=sorted(state.get("events", []), key=lambda e: e["t"]), rounds=state.get("round", 0),
                  elapsed_s=elapsed, vendor=state.get("vendor"))


def run(question: str, *, faults: FaultPlan | None = None, config: Config | None = None, checkpointer=None,
        thread_id: str | None = None, resume: bool = False, graph=None) -> Report:
    """Run (or, with resume=True, continue) one question. A crash inside the graph becomes status='failed' with the
    error, never an unhandled exception, so callers can count failures."""
    cfg = config or Config()
    faults = faults or FaultPlan()
    graph = graph or build_graph(cfg, faults, checkpointer)
    thread = thread_id or f"q{next(_ids)}"
    conf = {"configurable": {"thread_id": thread}} if checkpointer is not None else None
    t0 = time.perf_counter()
    try:
        state = graph.invoke(None if resume else {"question": question}, conf)
    except Exception as ex:  # noqa: BLE001
        partial = graph.get_state(conf).values if checkpointer is not None else {}
        rep = _report(partial, time.perf_counter() - t0)
        rep.status, rep.error = "failed", f"{type(ex).__name__}: {ex}"
        rep.answer = rep.answer or f"La ejecución falló: {rep.error}"
        return rep
    return _report(state, time.perf_counter() - t0)
