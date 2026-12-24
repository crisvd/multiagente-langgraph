"""Turn the event list into a readable timeline: what each agent did and how the system recovered."""
from __future__ import annotations

_TEXT = {
    "plan": "planned {tasks}",
    "planner_fallback": "PLANNER FAILED ({error}) -> falling back to the static plan {tasks}",
    "attempt_ok": "ok (attempt {attempt}, {source})",
    "attempt_timeout": "TIMEOUT (attempt {attempt}, {source})",
    "attempt_invalid": "INVALID OUTPUT (attempt {attempt}, {source}): {error}",
    "attempt_error": "ERROR (attempt {attempt}, {source}): {error}",
    "retry_wait": "retrying after {seconds}s",
    "fallback_used": "live source exhausted -> using CACHED data ({age_days} days old), marked stale",
    "worker_unavailable": "GAVE UP: {error}. Reported as unavailable; the other workers are unaffected",
    "draft": "draft #{round}: {claims} claims, unavailable={unavailable}, injected fault={fault}",
    "judge_pass": "round {round}: PASS",
    "judge_reject": "round {round}: REJECTED -> {action}; issues: {issues}",
    "complete": "released: complete answer (rounds={rounds})",
    "degraded": "released: DEGRADED answer, gaps are disclosed (rounds={rounds})",
    "escalate": "ESCALATED to a person: {reasons} (round {round})",
    "out_of_scope": "out of scope: {why}",
}


def render_trace(events: list[dict]) -> str:
    if not events:
        return "(no events)"
    t0 = min(e["t"] for e in events)
    lines = []
    for e in sorted(events, key=lambda x: x["t"]):
        fields = {k: v for k, v in e.items() if k not in ("t", "node", "kind")}
        try:
            msg = _TEXT.get(e["kind"], e["kind"]).format(**fields)
        except KeyError:
            msg = e["kind"] + " " + str(fields)
        lines.append(f"  +{e['t'] - t0:6.2f}s  {e['node']:<20} {msg}")
    return "\n".join(lines)
