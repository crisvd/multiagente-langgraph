"""Fault injection: make agents fail ON PURPOSE, deterministically, so recovery can be tested and measured.

A FaultPlan maps a call site to the list of faults its successive calls will suffer (None = behave normally):

    {"market:primary": ["timeout", "timeout"],   # first two live-API calls hang, the third works
     "market:cache":   [],                       # the cached copy always works
     "contract:primary": ["crash"],              # the first call raises
     "planner": ["crash"],                       # the planner fails once
     "synth": ["overclaim", "overclaim"]}        # the synthesizer invents a claim in its first two drafts

Call sites:  "<dimension>:primary", "<dimension>:cache", "planner", "synth".
Faults:      timeout   the call hangs longer than the attempt timeout (the worker gives up waiting)
             crash     the call raises (like an HTTP 503)
             garbage   the call returns something that does not match the contract
             slow      the call is slow but finishes inside the timeout (NOT a failure: must not be treated as one)
             overclaim (synth only) the draft contains a claim with no evidence, and a recommendation despite gaps

The plan is stateful (each call consumes one entry) and thread-safe, because workers run in parallel. `calls` counts how
many times each site was called, which is how tests prove that a resumed run did not repeat finished work.
"""
from __future__ import annotations

import random
import threading
from collections import Counter

WORKER_FAULTS = ("timeout", "crash", "garbage")
KNOWN = {"timeout", "crash", "garbage", "slow", "overclaim", None}


class FaultPlan:
    def __init__(self, plan: dict[str, list] | None = None, *, hang_s: float = 0.5, slow_s: float = 0.02):
        for site, seq in (plan or {}).items():
            bad = [f for f in seq if f not in KNOWN]
            if bad:
                raise ValueError(f"unknown fault {bad[0]!r} at {site!r}")
        self._plan = {k: list(v) for k, v in (plan or {}).items()}
        self.hang_s, self.slow_s = hang_s, slow_s
        self.calls: Counter = Counter()
        self._lock = threading.Lock()

    def take(self, site: str):
        with self._lock:
            self.calls[site] += 1
            seq = self._plan.get(site)
            return seq.pop(0) if seq else None

    @classmethod
    def parse(cls, spec: str, **kw) -> "FaultPlan":
        """'market:primary=timeout,timeout;synth=overclaim'  (an empty value or 'ok' means a normal call)."""
        plan: dict[str, list] = {}
        for part in filter(None, (p.strip() for p in spec.split(";"))):
            site, _, faults = part.partition("=")
            plan[site.strip()] = [None if f.strip() in ("", "ok") else f.strip() for f in faults.split(",")]
        return cls(plan, **kw)


def random_plan(seed: int, rate: float, dimensions, fallback_dimensions, attempts: int = 3, **kw) -> FaultPlan:
    """A reproducible random plan: every worker attempt, every fallback call, the planner and each synthesizer draft
    fails independently with probability `rate` (the planner with rate/2)."""
    rng = random.Random(seed)
    plan: dict[str, list] = {}
    for d in dimensions:
        plan[f"{d}:primary"] = [rng.choice(WORKER_FAULTS) if rng.random() < rate else None for _ in range(attempts)]
        if d in fallback_dimensions:
            plan[f"{d}:cache"] = [rng.choice(WORKER_FAULTS) if rng.random() < rate else None]
    plan["planner"] = ["crash" if rng.random() < rate / 2 else None]
    plan["synth"] = ["overclaim" if rng.random() < rate else None for _ in range(3)]
    return FaultPlan(plan, **kw)


def outage_plan(seed: int, rate: float, dimensions, fallback_dimensions, attempts: int = 3, **kw) -> FaultPlan:
    """CORRELATED failures: with probability `rate` a dimension's live source is down for the WHOLE run (every attempt
    fails), and the cached copy is down with the same probability. Retrying cannot help here, which is what real
    outages look like; independent per-call faults (random_plan) flatter retries."""
    rng = random.Random(seed)
    plan: dict[str, list] = {}
    for d in dimensions:
        plan[f"{d}:primary"] = ["crash"] * attempts if rng.random() < rate else []
        if d in fallback_dimensions:
            plan[f"{d}:cache"] = ["crash"] if rng.random() < rate else []
    return FaultPlan(plan, **kw)
