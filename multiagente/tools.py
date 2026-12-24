"""The four "tools" the workers use. Deterministic functions over a synthetic data file: no network, no model.

Each returns the same shape:  {"dimension": str, "vendor": str, "facts": [{"id", "text", "value"}, ...]}
A fact id is "<dimension>.<name>" (for example "reliability.uptime_pct"). Claims in an answer cite fact ids, which is
what lets the Judge (and the independent auditor in evals.py) check every statement against evidence.

`decide()` is the business rule that turns the facts into a recommendation. It is written once and used by the
Synthesizer (to produce the answer), the Judge (to verify it) and the auditor (to grade it).
"""
from __future__ import annotations

import json
import unicodedata
from datetime import date, timedelta
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "vendors.json"
DIMENSIONS = ("contract", "spend", "reliability", "market")
FALLBACK_DIMENSIONS = ("market",)          # only the market benchmark has a cached copy to fall back to
MINUTES_PER_YEAR = 365 * 24 * 60

_DATA = json.loads(DATA_FILE.read_text(encoding="utf-8"))
TODAY = date.fromisoformat(_DATA["today"])  # pinned so results are reproducible
VENDORS = _DATA["vendors"]


class UnknownVendor(KeyError):
    pass


def norm(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")


def find_vendor(text: str) -> str | None:
    t = norm(text)
    for key, v in VENDORS.items():
        if any(norm(a) in t for a in v["aliases"]) or key in t:
            return key
    return None


def clp(n: float) -> str:
    return "$" + f"{round(n):,}".replace(",", ".")


def _fact(dim: str, name: str, text: str, value) -> dict:
    return {"id": f"{dim}.{name}", "text": text, "value": value}


def _last3_avg(v: dict) -> float:
    return sum(v["spend_monthly_clp"][-3:]) / 3


def fetch(dimension: str, vendor: str, *, source: str = "primary") -> dict:
    """source='primary' is the live system; source='cache' is the stale copy of the market benchmark (market only)."""
    if vendor not in VENDORS:
        raise UnknownVendor(vendor)
    v = VENDORS[vendor]
    facts: list[dict] = []
    out = {"dimension": dimension, "vendor": vendor, "facts": facts}

    if dimension == "contract":
        c = v["contract"]
        renewal = date.fromisoformat(c["renewal_date"])
        deadline = renewal - timedelta(days=c["notice_days"])
        days_left = (deadline - TODAY).days
        facts += [
            _fact("contract", "renewal_date", f"El contrato se renueva el {renewal.isoformat()}"
                  + (" (renovación automática)" if c["auto_renew"] else ""), renewal.isoformat()),
            _fact("contract", "notice_deadline", f"El aviso de no renovación vence el {deadline.isoformat()} "
                  f"({c['notice_days']} días antes)", deadline.isoformat()),
            _fact("contract", "window_open", "La ventana de aviso sigue abierta ("
                  f"{days_left} días restantes)" if days_left >= 0 else
                  f"La ventana de aviso ya cerró (hace {-days_left} días)", days_left >= 0),
            _fact("contract", "penalty_pct", f"La penalidad por salida anticipada es {c['penalty_pct']}%", c["penalty_pct"]),
            _fact("contract", "sla_uptime_pct", f"El SLA comprometido es {c['sla_uptime_pct']}% de disponibilidad",
                  c["sla_uptime_pct"]),
        ]
    elif dimension == "spend":
        s = v["spend_monthly_clp"]
        first3, last3 = sum(s[:3]) / 3, _last3_avg(v)
        trend = round((last3 / first3 - 1) * 100, 1)
        facts += [
            _fact("spend", "annual_total_clp", f"Gasto de los últimos 12 meses: {clp(sum(s))}", sum(s)),
            _fact("spend", "last3_avg_clp", f"Promedio mensual de los últimos 3 meses: {clp(last3)}", round(last3)),
            _fact("spend", "trend_pct", f"El gasto mensual subió {trend}% entre el primer y el último trimestre", trend),
        ]
    elif dimension == "reliability":
        down = sum(i["minutes_down"] for i in v["incidents"])
        uptime = round((1 - down / MINUTES_PER_YEAR) * 100, 3)
        sla = v["contract"]["sla_uptime_pct"]
        facts += [
            _fact("reliability", "incident_count", f"Hubo {len(v['incidents'])} incidentes en los últimos 12 meses",
                  len(v["incidents"])),
            _fact("reliability", "downtime_minutes", f"Tiempo total caído: {down} minutos", down),
            _fact("reliability", "uptime_pct", f"Disponibilidad medida: {uptime}%", uptime),
            _fact("reliability", "sla_breach", "La disponibilidad medida " + ("NO cumple" if uptime < sla else "cumple")
                  + f" el SLA de {sla}%", uptime < sla),
        ]
    elif dimension == "market":
        if source == "cache":
            bench = v["market"]["cache"]["benchmark_monthly_clp"]
            out["age_days"] = v["market"]["cache"]["age_days"]
        else:
            bench = v["market"]["benchmark_monthly_clp"]
        gap = round((_last3_avg(v) / bench - 1) * 100, 1)
        facts += [
            _fact("market", "benchmark_monthly_clp", f"El precio de mercado comparable es {clp(bench)} al mes", bench),
            _fact("market", "price_gap_pct", f"Se paga {abs(gap)}% " + ("más" if gap > 0 else "menos") + " que el mercado", gap),
        ]
    else:
        raise ValueError(f"unknown dimension '{dimension}'")
    return out


def decide(values: dict) -> dict:
    """Recommendation rule, from the values of three facts. Issues: SLA breached (+1), price more than 10% above the
    market (+1), more than 25% above (+1 more). 0 issues -> RENOVAR, 1-2 -> RENEGOCIAR, 3 -> NO RENOVAR.
    A closed notice window does not change the decision; it is reported as a caveat."""
    breach = bool(values["reliability.sla_breach"])
    gap = float(values["market.price_gap_pct"])
    issues = int(breach) + int(gap > 10) + int(gap > 25)
    decision = "RENOVAR" if issues == 0 else "RENEGOCIAR" if issues <= 2 else "NO RENOVAR"
    caveats = []
    if not values["contract.window_open"]:
        caveats.append("La ventana de aviso ya cerró: salir sin penalidad ya no es posible.")
    return {"decision": decision, "issues": issues, "caveats": caveats}


def ground_truth(vendor: str, *, market_source: str = "primary") -> dict:
    """Clean (fault-free) facts by id, and the recommendation they imply. Used only by the independent auditor."""
    facts = {}
    for d in DIMENSIONS:
        for f in fetch(d, vendor, source=market_source if d == "market" else "primary")["facts"]:
            facts[f["id"]] = f["value"]
    return {"facts": facts, "recommendation": decide(facts)}
