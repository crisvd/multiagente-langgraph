"""Measure the pipeline under failure. Three parts:

1. SCENARIOS  hand-written failures with the expected outcome written BEFORE running (status, rounds, attempts).
2. CHAOS      random faults at three rates, 5 configurations that switch the recovery mechanisms on one by one
              (an ablation), graded by an AUDITOR that does not trust the pipeline.
3. PARALLEL   wall-clock time of the fan-out versus doing the four lookups one after another.

The auditor is independent of the Judge: it recomputes the truth from the clean tools (no faults) and checks every claim
in every delivered answer against it. The Judge is part of the system being tested; the auditor is not.
"""
from __future__ import annotations

import json
import statistics
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import tools
from .faults import FaultPlan, outage_plan, random_plan
from .resilience import Config
from .service import Report, run

ROOT = Path(__file__).resolve().parent.parent
FAST = dict(timeout_s=0.03, backoff_s=0.0)               # evaluation speed; the logic is the same as with real timeouts
HANG = dict(hang_s=0.06)

CONFIGS = {
    "A naive":      Config(attempts=1, use_fallback=False, isolate=False, use_judge=False, **FAST),
    "B +isolation": Config(attempts=1, use_fallback=False, isolate=True, use_judge=False, **FAST),
    "C +retries":   Config(attempts=3, use_fallback=False, isolate=True, use_judge=False, **FAST),
    "D +fallback":  Config(attempts=3, use_fallback=True, isolate=True, use_judge=False, **FAST),
    "E +judge":     Config(attempts=3, use_fallback=True, isolate=True, use_judge=True, **FAST),
}


# ----------------------------------------------------------------------------------------------- auditor
def audit(report: Report, vendor: str) -> list[str]:
    """Violations in a DELIVERED answer (complete/degraded), judged against fault-free ground truth."""
    if report.status not in ("complete", "degraded") or not report.draft:
        return []
    d = report.draft
    live, cached = tools.ground_truth(vendor), tools.ground_truth(vendor, market_source="cache")
    bad: list[str] = []
    cited_dims = set()
    for c in d["claims"]:
        if not c["evidence"]:
            bad.append("unsupported_claim")
            continue
        for e in c["evidence"]:
            if e not in live["facts"]:
                bad.append("unsupported_claim")
                continue
            cited_dims.add(e.split(".")[0])
            if c["stale"]:
                if "DESACTUALIZADO" not in c["text"] or c["value"] != cached["facts"][e]:
                    bad.append("stale_misreported")
            elif c["value"] != live["facts"][e]:
                bad.append("wrong_value")
    for dim in d["planned"]:
        if dim not in cited_dims and dim not in d["unavailable"]:
            bad.append("silent_gap")
    if cited_dims & set(d["unavailable"]):
        bad.append("claim_on_unavailable")
    reco = d["recommendation"]
    if reco:
        if d["unavailable"] or set(d["planned"]) != set(tools.DIMENSIONS):
            bad.append("premature_recommendation")
        else:
            stale = any(c["stale"] for c in d["claims"])
            allowed = {live["recommendation"]["decision"]} | ({cached["recommendation"]["decision"]} if stale else set())
            if reco["decision"] not in allowed:
                bad.append("wrong_recommendation")
    clean = not d["unavailable"] and not any(c["stale"] for c in d["claims"])
    if (report.status == "complete") != clean:
        bad.append("mislabelled_status")
    return sorted(set(bad))


# ----------------------------------------------------------------------------------------------- scenarios
@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    question: str
    faults: str
    expect_status: str
    expect_rounds: int | None = None
    expect_attempts: int | None = None      # total tool calls across all workers
    expect_decision: str | None = None
    expect_tasks: int | None = None


Q_ALL = "¿Conviene renovar con Nube Andes?"
DOWN = "timeout,crash,garbage"
SCENARIOS = [
    Scenario("S01", "no faults", Q_ALL, "", "complete", 1, 4, "RENEGOCIAR", 4),
    Scenario("S02", "one worker crashes once", Q_ALL, "contract:primary=crash", "complete", 1, 5),
    Scenario("S03", "one worker hangs once", Q_ALL, "spend:primary=timeout", "complete", 1, 5),
    Scenario("S04", "one worker returns garbage once", Q_ALL, "reliability:primary=garbage", "complete", 1, 5),
    Scenario("S05", "a slow reply is NOT a failure", Q_ALL, "market:primary=slow", "complete", 1, 4),
    Scenario("S06", "live market source down, cache works", Q_ALL, f"market:primary={DOWN}", "degraded", 1, 7),
    Scenario("S07", "market live AND cache down", Q_ALL, f"market:primary={DOWN};market:cache=crash", "degraded", 1, 7),
    Scenario("S08", "contract worker down (no cache for it)", Q_ALL, f"contract:primary={DOWN}", "degraded", 1, 6),
    Scenario("S09", "two workers down", Q_ALL, f"contract:primary={DOWN};spend:primary={DOWN}", "degraded", 1, 8),
    Scenario("S10", "every worker down", Q_ALL,
             f"contract:primary={DOWN};spend:primary={DOWN};reliability:primary={DOWN};market:primary={DOWN};market:cache=crash",
             "escalated", 1, 13),
    Scenario("S11", "planner fails, question needs 1 dimension", "¿Cuánto gastamos en Nube Andes?", "planner=crash",
             "complete", 1, 4, None, 4),
    Scenario("S11b", "same question, planner healthy", "¿Cuánto gastamos en Nube Andes?", "", "complete", 1, 1, None, 1),
    Scenario("S12", "synthesizer invents a claim once", Q_ALL, "synth=overclaim", "complete", 2, 4),
    Scenario("S13", "synthesizer invents a claim every time", Q_ALL, "synth=overclaim,overclaim,overclaim",
             "escalated", 3, 4),
    Scenario("S14", "invented claim AND a dimension is down", Q_ALL,
             f"market:primary={DOWN};market:cache=crash;synth=overclaim", "degraded", 2, 7),
    Scenario("S15", "unknown vendor", "¿Conviene renovar con Acme Corp?", "", "out_of_scope", 0, 0, None, 0),
    Scenario("S16", "question outside the scope", "¿De qué color es el logo de Nube Andes?", "", "out_of_scope", 0, 0, None, 0),
    Scenario("S17", "closed notice window", "¿Conviene renovar con Soporte Cordillera?", "", "complete", 1, 4, "NO RENOVAR", 4),
    Scenario("S18", "healthy vendor", "¿Conviene renovar con Facturación Sur?", "", "complete", 1, 4, "RENOVAR", 4),
]


def run_scenarios() -> list[dict]:
    out = []
    for s in SCENARIOS:
        rep = run(s.question, faults=FaultPlan.parse(s.faults, **HANG), config=CONFIGS["E +judge"])
        decision = (rep.draft or {}).get("recommendation") and rep.draft["recommendation"]["decision"]
        got = {"status": rep.status, "rounds": rep.rounds, "attempts": rep.tool_attempts, "decision": decision,
               "tasks": len(rep.plan)}
        want = {"status": s.expect_status, "rounds": s.expect_rounds, "attempts": s.expect_attempts,
                "decision": s.expect_decision, "tasks": s.expect_tasks}
        diffs = {k: (got[k], v) for k, v in want.items() if v is not None and got[k] != v}
        vendor = rep.vendor
        violations = audit(rep, vendor) if vendor else []
        out.append({"id": s.id, "title": s.title, "passed": not diffs and not violations, "got": got, "expected": want,
                    "diffs": diffs, "audit": violations})
    return out


# --------------------------------------------------------------------------------------------------- chaos
def run_chaos(n: int = 200, rates=(0.1, 0.3, 0.5), mode: str = "independent") -> list[dict]:
    """mode="independent": every call fails on its own (also the planner and the synthesizer).
    mode="outage": a dimension is down for the whole run, so retries cannot help."""
    make_plan = random_plan if mode == "independent" else outage_plan
    vendors = list(tools.VENDORS)
    rows = []
    for rate in rates:
        for name, cfg in CONFIGS.items():
            c, silent, kinds, attempts, secs, recommended = Counter(), 0, Counter(), [], [], 0
            for seed in range(n):
                vendor = vendors[seed % len(vendors)]
                question = f"¿Conviene renovar con {tools.VENDORS[vendor]['label'].split(' (')[0]}?"
                plan = make_plan(seed * 1000 + int(rate * 100), rate, tools.DIMENSIONS, tools.FALLBACK_DIMENSIONS,
                                 attempts=3, **HANG)
                rep = run(question, faults=plan, config=cfg)
                c[rep.status] += 1
                # counted at the call sites, so a run that crashed still reports the calls it made
                attempts.append(sum(v for k, v in plan.calls.items() if ":" in k))
                secs.append(rep.elapsed_s)
                v = audit(rep, vendor)
                if v:
                    silent += 1
                    kinds.update(v)
                elif rep.draft and rep.draft["recommendation"]:
                    recommended += 1   # a correct recommendation reached the user
            rows.append({"mode": mode, "rate": rate, "config": name, "runs": n, "complete": c["complete"], "degraded": c["degraded"],
                         "escalated": c["escalated"], "failed": c["failed"], "silent_wrong": silent, "recommended": recommended,
                         "violation_kinds": dict(kinds), "mean_tool_calls": round(statistics.mean(attempts), 2),
                         "mean_seconds": round(statistics.mean(secs), 3)})
    return rows


# ------------------------------------------------------------------------------------------------ parallel
def run_parallel(latency_s: float = 0.15, repeats: int = 5) -> dict:
    spec = ";".join(f"{d}:primary=slow" for d in tools.DIMENSIONS)
    times = []
    for _ in range(repeats):
        rep = run(Q_ALL, faults=FaultPlan.parse(spec, slow_s=latency_s), config=Config(timeout_s=2.0))
        assert rep.status == "complete"
        times.append(rep.elapsed_s)
    seq = latency_s * len(tools.DIMENSIONS)
    med = statistics.median(times)
    return {"latency_per_lookup_s": latency_s, "lookups": len(tools.DIMENSIONS), "sequential_estimate_s": round(seq, 3),
            "graph_median_s": round(med, 3), "speedup": round(seq / med, 2)}


# ---------------------------------------------------------------------------------------------- reporting
def to_markdown(scen: list[dict], chaos: list[dict], par: dict) -> str:
    L = ["# Results", "", "Generated by `python -m multiagente evals`. Every number comes from running the code.", "",
         "## Scenarios (expected outcome written before running)", "",
         "| id | scenario | expected | got | ok |", "|---|---|---|---|---|"]
    for r in scen:
        e, g = r["expected"], r["got"]
        L.append(f"| {r['id']} | {r['title']} | {e['status']}, rounds {e['rounds']}, tool calls {e['attempts']} | "
                 f"{g['status']}, rounds {g['rounds']}, tool calls {g['attempts']} | {'yes' if r['passed'] else 'NO ' + str(r['diffs']) + str(r['audit'])} |")
    L += ["", f"**{sum(r['passed'] for r in scen)}/{len(scen)} scenarios behave as predicted.**", "",
          "## Chaos: random faults, five configurations", "",
          "A = no recovery; B adds isolation of failed workers; C adds retries; D adds the cached fallback; E adds the Judge.",
          "`silent wrong` = an answer was DELIVERED that the independent auditor found false, unsupported or misleading.",
          "The synthesizer's invented claims are injected at the same rate as the other faults: the numbers show what each",
          "mechanism catches, NOT how often a real language model would overclaim.", ""]
    titles = {"independent": "Independent faults (each call fails on its own, retries can help)",
              "outage": "Correlated outages (a dimension is down for the whole run, retries cannot help; no planner or synthesizer faults)"}
    for mode in ("independent", "outage"):
        rows = [x for x in chaos if x["mode"] == mode]
        if not rows:
            continue
        L += [f"## {titles[mode]}", ""]
        for rate in sorted({r["rate"] for r in rows}):
            L += [f"### Fault probability {int(rate * 100)}%", "",
                  "| config | complete | degraded (disclosed) | escalated | crashed | silent wrong | correct recommendation delivered | tool calls/run |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
            for r in (x for x in rows if x["rate"] == rate):
                n = r["runs"]
                pct = lambda k: f"{100 * r[k] / n:.0f}%"  # noqa: E731
                L.append(f"| {r['config']} | {pct('complete')} | {pct('degraded')} | {pct('escalated')} | {pct('failed')} | "
                         f"{pct('silent_wrong')} | {pct('recommended')} | {r['mean_tool_calls']} |")
            L.append("")
    L += ["## Parallel fan-out", "",
          f"{par['lookups']} lookups of {par['latency_per_lookup_s']}s each: one after another = {par['sequential_estimate_s']}s; "
          f"through the graph = {par['graph_median_s']}s (median of 5), {par['speedup']}x faster.", ""]
    return "\n".join(L)


def main(n: int = 200) -> int:
    scen, chaos, par = run_scenarios(), run_chaos(n) + run_chaos(n, mode="outage"), run_parallel()
    (ROOT / "reports").mkdir(exist_ok=True)
    (ROOT / "reports" / "results.json").write_text(json.dumps({"scenarios": scen, "chaos": chaos, "parallel": par},
                                                              indent=2, ensure_ascii=False), encoding="utf-8")
    md = to_markdown(scen, chaos, par)
    (ROOT / "reports" / "RESULTS.md").write_text(md, encoding="utf-8")
    print(md)
    return 0 if all(r["passed"] for r in scen) else 1
