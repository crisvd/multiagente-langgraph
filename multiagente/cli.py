"""CLI.

  python -m multiagente ask "¿Conviene renovar con Nube Andes?" [--faults "market:primary=timeout,crash"] [--trace]
  python -m multiagente scenarios            the 19 hand-written failure scenarios (exit 1 if any behaves differently than predicted)
  python -m multiagente evals [--n 200]      scenarios + chaos ablation + parallel timing; writes reports/
  python -m multiagente crash-demo           kill the run mid-way, resume from the SQLite checkpoint, show no work is repeated
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from .faults import FaultPlan
from .resilience import Config
from .service import make_checkpointer, run
from .trace import render_trace


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="multiagente")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask")
    a.add_argument("question")
    a.add_argument("--faults", default="", help="e.g. 'market:primary=timeout,crash;synth=overclaim'")
    a.add_argument("--trace", action="store_true", help="print what every agent did")
    a.add_argument("--timeout", type=float, default=0.2, help="seconds to wait for one tool call")
    sub.add_parser("scenarios")
    e = sub.add_parser("evals")
    e.add_argument("--n", type=int, default=200, help="random runs per configuration and fault rate")
    sub.add_parser("crash-demo")
    args = p.parse_args(argv)

    if args.cmd == "ask":
        rep = run(args.question, faults=FaultPlan.parse(args.faults, hang_s=args.timeout * 3),
                  config=Config(timeout_s=args.timeout, backoff_s=0.05))
        print(f"[{rep.status}] rounds={rep.rounds} tool_calls={rep.tool_attempts} time={rep.elapsed_s:.2f}s\n")
        print(rep.answer)
        if args.trace:
            print("\nTrace:\n" + render_trace(rep.events))
        return 0 if rep.status != "failed" else 1
    if args.cmd == "scenarios":
        from .evals import run_scenarios

        res = run_scenarios()
        for r in res:
            print(f"{'ok  ' if r['passed'] else 'FAIL'} {r['id']:<5}{r['title']:<45} -> {r['got']['status']}"
                  + ("" if r["passed"] else f"  diffs={r['diffs']} audit={r['audit']}"))
        return 0 if all(r["passed"] for r in res) else 1
    if args.cmd == "evals":
        from .evals import main as evals_main

        return evals_main(args.n)
    if args.cmd == "crash-demo":
        return _crash_demo()
    return 2


def _crash_demo() -> int:
    from .graph import SimulatedCrash  # noqa: F401  (documented: the fault that stands for a dead process)

    db = Path(tempfile.mkdtemp()) / "checkpoints.sqlite"
    faults = FaultPlan.parse("synth=crash")
    cp = make_checkpointer(str(db))
    cfg = Config(timeout_s=0.2, backoff_s=0.0)
    q = "¿Conviene renovar con Nube Andes?"
    first = run(q, faults=faults, config=cfg, checkpointer=cp, thread_id="demo")
    print(f"1) first run: status={first.status}  ({first.error})")
    print(f"   workers finished before the crash: {sorted(r['dimension'] for r in first.results)}")
    print(f"   tool calls so far: { {k: v for k, v in faults.calls.items() if k.endswith(':primary')} }")
    second = run(q, faults=faults, config=cfg, checkpointer=cp, thread_id="demo", resume=True)
    print(f"2) resumed from the checkpoint: status={second.status}, rounds={second.rounds}")
    print(f"   tool calls after resume:  { {k: v for k, v in faults.calls.items() if k.endswith(':primary')} }  (unchanged: nothing was repeated)")
    return 0 if second.status == "complete" else 1
