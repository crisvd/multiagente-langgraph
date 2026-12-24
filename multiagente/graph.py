"""The LangGraph pipeline.

    START -> planner ──(one Send per task)──> worker ×N  (parallel) ──> synthesize ──> judge ─┬─ pass ───────> finish
                 │                                                          ▲                  ├─ revise ─────┘ (loop, bounded)
                 └─ empty plan ────────────────────────────────> finish     └──────────────────└─ escalate ──> escalate

* Fan-out is the `Send` API: the planner's tasks become parallel `worker` invocations, each with its own input. Their
  outputs are merged by the `operator.add` reducers on `results` and `events`.
* `synthesize` runs once, after ALL workers finished (LangGraph runs it in the next superstep).
* The Judge decides: pass, send back for revision, or escalate to a person. The loop is bounded by `max_rounds`.
* With a checkpointer, every superstep is saved. If the process dies after the workers finished, `resume` continues from
  the synthesizer and does NOT call the tools again.
"""
from __future__ import annotations

import operator
import time
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from . import agents, tools
from .resilience import Config, run_worker


class State(TypedDict, total=False):
    question: str
    vendor: str | None
    plan: list[dict]
    plan_why: str
    results: Annotated[list[dict], operator.add]     # one entry per worker, merged from the parallel branches
    events: Annotated[list[dict], operator.add]      # the trace: every attempt, retry, fallback, verdict
    draft: dict
    verdict: dict
    round: int
    final: dict


class SimulatedCrash(RuntimeError):
    """Stands for 'the process died here' (used by tests and the demo to prove checkpoint recovery)."""


def _ev(node: str, kind: str, **kw) -> dict:
    return {"t": time.monotonic(), "node": node, "kind": kind, **kw}


def build_graph(cfg: Config, faults, checkpointer=None):
    cfg.validate()

    def planner(state: State) -> dict:
        question = state["question"]
        try:
            fault = faults.take("planner")
            if fault:
                raise RuntimeError(f"planner failed ({fault})")
            p = agents.plan_question(question)
            kind = "plan"
        except Exception as ex:  # noqa: BLE001
            p = agents.static_plan(question)
            return {"vendor": p["vendor"], "plan": p["tasks"], "plan_why": p["why"],
                    "events": [_ev("planner", "planner_fallback", error=str(ex), tasks=[t["dimension"] for t in p["tasks"]])]}
        return {"vendor": p["vendor"], "plan": p["tasks"], "plan_why": p["why"],
                "events": [_ev("planner", kind, tasks=[t["dimension"] for t in p["tasks"]], why=p["why"])]}

    def route_plan(state: State):
        if not state["plan"]:
            return "finish"
        return [Send("worker", {"task": t, "vendor": state["vendor"]}) for t in state["plan"]]

    def worker(payload: dict) -> dict:
        result, events = run_worker(payload["task"], payload["vendor"], cfg, faults)
        return {"results": [result], "events": events}

    def synthesize(state: State) -> dict:
        n = state.get("round", 0) + 1
        fault = faults.take("synth")
        if fault == "crash":
            raise SimulatedCrash("process died while synthesizing")
        ordered = sorted(state["results"], key=lambda r: r["task_id"])
        draft = agents.compose(state["vendor"], state["plan"], ordered, round_no=n, feedback=state.get("verdict"),
                               fault=fault)
        return {"draft": draft, "round": n,
                "events": [_ev("synthesizer", "draft", round=n, claims=len(draft["claims"]),
                               unavailable=draft["unavailable"], fault=fault)]}

    def after_synthesize(state: State) -> str:
        return "judge" if cfg.use_judge else "finish"

    def judge(state: State) -> dict:
        ordered = sorted(state["results"], key=lambda r: r["task_id"])
        verdict = agents.judge(state["draft"], state["plan"], ordered)
        kind = "judge_pass" if verdict["ok"] else "judge_reject"
        return {"verdict": verdict, "events": [_ev("judge", kind, round=state["round"], action=verdict["action"],
                                                   issues=[i["code"] for i in verdict["issues"]])]}

    def after_judge(state: State) -> str:
        v = state["verdict"]
        if v["ok"]:
            return "finish"
        if v["action"] == "escalate" or state["round"] >= cfg.max_rounds:
            return "escalate"
        return "synthesize"

    def finish(state: State) -> dict:
        if not state.get("plan"):
            reason = state.get("plan_why", "out of scope")
            return {"final": {"status": "out_of_scope", "answer": f"No puedo ayudar con eso: {reason}.", "draft": None},
                    "events": [_ev("finish", "out_of_scope", why=reason)]}
        d = state["draft"]
        clean = not d["unavailable"] and not any(c["stale"] for c in d["claims"])
        status = "complete" if clean else "degraded"
        return {"final": {"status": status, "answer": agents.render_answer(d), "draft": d},
                "events": [_ev("finish", status, rounds=state["round"])]}

    def escalate(state: State) -> dict:
        v = state.get("verdict", {})
        codes = [i["code"] for i in v.get("issues", [])]
        usable = [f"{f['id']}: {f['text']}" for r in sorted(state["results"], key=lambda r: r["task_id"])
                  if r["status"] in ("ok", "stale") for f in r["facts"]]
        text = ("Derivo este caso a una persona: no logré producir una respuesta verificable.\n"
                f"Motivo: {', '.join(codes) or 'sin detalle'} (ronda {state.get('round', 0)}).\n"
                "Evidencia reunida hasta ahora (no es una respuesta):\n" + "\n".join(f"  - {u}" for u in usable))
        return {"final": {"status": "escalated", "answer": text, "draft": None, "reason": codes},
                "events": [_ev("escalate", "escalate", reasons=codes, round=state.get("round", 0))]}

    g = StateGraph(State)
    for name, fn in (("planner", planner), ("worker", worker), ("synthesize", synthesize), ("judge", judge),
                     ("finish", finish), ("escalate", escalate)):
        g.add_node(name, fn)
    g.add_edge(START, "planner")
    g.add_conditional_edges("planner", route_plan, ["worker", "finish"])
    g.add_edge("worker", "synthesize")
    g.add_conditional_edges("synthesize", after_synthesize, ["judge", "finish"])
    g.add_conditional_edges("judge", after_judge, ["finish", "synthesize", "escalate"])
    g.add_edge("finish", END)
    g.add_edge("escalate", END)
    return g.compile(checkpointer=checkpointer)
