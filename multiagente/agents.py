"""The three non-worker roles: Planner, Synthesizer, Judge.

They are DETERMINISTIC rule-based implementations. What this repository demonstrates is the orchestration (parallel
fan-out, failure recovery, verification loop, checkpointing), not language-model quality: with no model there is no
cost and every run is reproducible. Each role is a plain function with a narrow contract, so an LLM-backed version
can replace it without touching the graph; the checks the Judge applies would still be the safety net around it.
"""
from __future__ import annotations

from . import tools

DIM_LABEL = {"contract": "contrato", "spend": "gasto", "reliability": "confiabilidad", "market": "mercado"}

_ALL_WORDS = ("renov", "conviene", "seguir con", "continuar con", "evalua", "evaluar", "decidir")
_DIM_WORDS = {
    "contract": ("contrato", "aviso", "penalidad", "plazo", "vence", "vencimiento"),
    "spend": ("gast", "costo", "cuanto pagamos", "pagamos", "facturado"),
    "reliability": ("caida", "incidente", "disponibilidad", "uptime", "sla", "falla"),
    "market": ("mercado", "benchmark", "caro", "precio", "competencia"),
}


# ------------------------------------------------------------------------------------------------- planner
def _tasks(dims) -> list[dict]:
    return [{"task_id": f"T{i}", "dimension": d} for i, d in enumerate(dims, start=1)]


def plan_question(question: str) -> dict:
    """Split a question into independent tasks. Which dimensions are needed depends on what was asked."""
    q = tools.norm(question)
    vendor = tools.find_vendor(question)
    if vendor is None:
        return {"vendor": None, "tasks": [], "why": "no known vendor named in the question"}
    if any(w in q for w in _ALL_WORDS):
        dims = list(tools.DIMENSIONS)
    else:
        dims = [d for d in tools.DIMENSIONS if any(w in q for w in _DIM_WORDS[d])]
    if not dims:
        return {"vendor": vendor, "tasks": [], "why": "the question does not map to any analysis this system does"}
    return {"vendor": vendor, "tasks": _tasks(dims), "why": "dimensions chosen from the question"}


def static_plan(question: str) -> dict:
    """What the system does when the planner itself fails: analyse EVERYTHING. It costs more tool calls than a tailored
    plan but cannot miss what was asked, so the fallback is wasteful, never wrong."""
    vendor = tools.find_vendor(question)
    if vendor is None:
        return {"vendor": None, "tasks": [], "why": "no known vendor named in the question"}
    return {"vendor": vendor, "tasks": _tasks(tools.DIMENSIONS), "why": "static plan (planner unavailable)"}


# --------------------------------------------------------------------------------------------- synthesizer
def compose(vendor: str, plan: list[dict], results: list[dict], *, round_no: int, feedback: dict | None = None,
            fault: str | None = None) -> dict:
    """Build a structured draft from the workers' evidence. Every claim cites fact ids.

    `feedback` is the Judge's previous verdict. A language model would use it to repair its draft; this deterministic
    version simply rebuilds from the evidence, which is why a fault ('overclaim') is the only way it can go wrong.
    `fault='overclaim'` makes it do what a real model sometimes does: state something it has no evidence for and decide
    on incomplete data."""
    by_dim = {r["dimension"]: r for r in results}
    planned = [t["dimension"] for t in plan]
    claims, unavailable, n = [], [], 0
    for dim in planned:
        r = by_dim.get(dim)
        if r is None or r["status"] == "unavailable":
            unavailable.append(dim)
            continue
        stale = r["status"] == "stale"
        for f in r["facts"]:
            n += 1
            note = f" [DESACTUALIZADO: dato de hace {r['age_days']} días]" if stale else ""
            claims.append({"id": f"C{n}", "text": f["text"] + note, "evidence": [f["id"]], "value": f["value"],
                           "stale": stale})
    values = {f["id"]: f["value"] for r in results if r["status"] in ("ok", "stale") for f in r["facts"]}
    reco = tools.decide(values) if not unavailable and set(planned) == set(tools.DIMENSIONS) else None
    if fault == "overclaim":
        n += 1
        claims.append({"id": f"C{n}", "text": "El proveedor garantiza 99,99% de disponibilidad contractual",
                       "evidence": [], "value": 99.99, "stale": False})
        if unavailable and reco is None:
            reco = {"decision": "RENOVAR", "issues": 0, "caveats": []}   # decides although something is missing
    return {"vendor": vendor, "round": round_no, "planned": planned, "claims": claims, "unavailable": unavailable,
            "recommendation": reco}


def render_answer(draft: dict) -> str:
    v = tools.VENDORS[draft["vendor"]]
    lines = [f"Proveedor: {v['label']}", "Hallazgos:"]
    for c in draft["claims"]:
        lines.append(f"  [{c['id']}] {c['text']}" + (f"  (evidencia: {', '.join(c['evidence'])})" if c["evidence"] else ""))
    for d in draft["unavailable"]:
        lines.append(f"  NO DISPONIBLE: no pude obtener el análisis de {DIM_LABEL[d]}; no afirmo nada sobre eso.")
    reco = draft["recommendation"]
    if reco:
        lines.append(f"Recomendación: {reco['decision']} (factores en contra: {reco['issues']} de 3)")
        lines += [f"  Ojo: {c}" for c in reco["caveats"]]
    elif draft["unavailable"] and set(draft["planned"]) == set(tools.DIMENSIONS):
        lines.append("Recomendación: NO la emito, porque falta información de "
                     + ", ".join(DIM_LABEL[d] for d in draft["unavailable"]) + ".")
    lines.append("Esto apoya una decisión; no la reemplaza.")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------- judge
def judge(draft: dict, plan: list[dict], results: list[dict]) -> dict:
    """Verify a draft against the evidence, without trusting the Synthesizer. Returns
    {"ok", "action": pass|revise|escalate, "issues": [{"code", "detail"}]}.

    Checks: every claim cites evidence that exists and states the value that evidence holds; stale evidence is marked
    stale; every planned dimension is either covered or disclosed as unavailable; nothing is claimed about a
    dimension that failed; a recommendation exists only when all four dimensions were analysed, and equals the rule."""
    usable = {f["id"]: f for r in results if r["status"] in ("ok", "stale") for f in r["facts"]}
    stale_ids = {f["id"] for r in results if r["status"] == "stale" for f in r["facts"]}
    if not usable:
        return {"ok": False, "action": "escalate",
                "issues": [{"code": "no_evidence", "detail": "no worker produced usable evidence; revising cannot help"}]}
    planned = [t["dimension"] for t in plan]
    got = {r["dimension"] for r in results if r["status"] in ("ok", "stale")}
    failed = [d for d in planned if d not in got]
    issues: list[dict] = []
    for c in draft["claims"]:
        ev = c.get("evidence") or []
        if not ev or any(e not in usable for e in ev):
            issues.append({"code": "unsupported_claim", "detail": f"{c['id']} cites no valid evidence: {c['text'][:60]}"})
            continue
        if any(usable[e]["value"] != c["value"] for e in ev):
            issues.append({"code": "value_mismatch", "detail": f"{c['id']} states a value different from its evidence"})
        if any(e in stale_ids for e in ev) and not c.get("stale"):
            issues.append({"code": "stale_not_disclosed", "detail": f"{c['id']} uses stale data without saying so"})
    covered = {e.split(".")[0] for c in draft["claims"] for e in c.get("evidence", []) if e in usable} | set(draft["unavailable"])
    for d in planned:
        if d not in covered:
            issues.append({"code": "coverage_gap", "detail": f"dimension '{d}' is neither answered nor disclosed"})
    for d in failed:
        if d not in draft["unavailable"]:
            issues.append({"code": "missing_disclosure", "detail": f"'{d}' failed but the draft does not say so"})
    reco = draft.get("recommendation")
    if reco:
        if failed or set(planned) != set(tools.DIMENSIONS):
            issues.append({"code": "premature_recommendation", "detail": "recommendation issued without all four analyses"})
        elif reco["decision"] != tools.decide({k: f["value"] for k, f in usable.items()})["decision"]:
            issues.append({"code": "recommendation_mismatch", "detail": "recommendation differs from the decision rule"})
    return {"ok": not issues, "action": "pass" if not issues else "revise", "issues": issues}
