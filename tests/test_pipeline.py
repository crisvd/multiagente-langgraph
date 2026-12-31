"""Tests for the multi-agent pipeline. Standard library `unittest` (same runner as the sister repositories).

    python -m unittest discover -s tests -v
"""
import operator
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Annotated, TypedDict

from multiagente import agents, tools
from multiagente.evals import CONFIGS, HANG, audit, run_chaos, run_parallel, run_scenarios
from multiagente.faults import FaultPlan, outage_plan, random_plan
from multiagente.graph import SimulatedCrash
from multiagente.resilience import Config, InvalidOutput, WorkerFailed, run_worker, validate_result
from multiagente.service import Report, make_checkpointer, run

FAST = Config(timeout_s=0.05, backoff_s=0.0)
Q = "¿Conviene renovar con Nube Andes?"
DOWN = "timeout,crash,garbage"


def worker(spec: str, dim: str = "contract", cfg: Config = FAST, sleep=lambda s: None):
    plan = FaultPlan.parse(spec, hang_s=0.2)
    res, events = run_worker({"task_id": "T1", "dimension": dim}, "nube-andes", cfg, plan, sleep=sleep)
    return res, events, plan


# ------------------------------------------------------------------------------------------------ tools
class ToolsTests(unittest.TestCase):
    def test_every_dimension_returns_facts_with_namespaced_ids(self):
        for d in tools.DIMENSIONS:
            out = tools.fetch(d, "nube-andes")
            self.assertTrue(out["facts"])
            self.assertTrue(all(f["id"].startswith(d + ".") for f in out["facts"]))

    def test_known_numbers(self):
        facts = tools.ground_truth("nube-andes")["facts"]
        self.assertEqual(facts["reliability.downtime_minutes"], 600)
        self.assertEqual(facts["reliability.uptime_pct"], 99.886)
        self.assertTrue(facts["reliability.sla_breach"])
        self.assertEqual(facts["market.price_gap_pct"], 17.9)
        self.assertTrue(facts["contract.window_open"])
        self.assertFalse(tools.ground_truth("soporte-cordillera")["facts"]["contract.window_open"])

    def test_decision_rule(self):
        base = {"reliability.sla_breach": False, "market.price_gap_pct": 0.0, "contract.window_open": True}
        self.assertEqual(tools.decide(base)["decision"], "RENOVAR")
        self.assertEqual(tools.decide({**base, "reliability.sla_breach": True})["decision"], "RENEGOCIAR")
        self.assertEqual(tools.decide({**base, "market.price_gap_pct": 11.0})["decision"], "RENEGOCIAR")
        self.assertEqual(tools.decide({**base, "market.price_gap_pct": 26.0, "reliability.sla_breach": True})["decision"],
                         "NO RENOVAR")
        self.assertTrue(tools.decide({**base, "contract.window_open": False})["caveats"])

    def test_the_three_vendors_get_the_three_different_decisions(self):
        got = {v: tools.ground_truth(v)["recommendation"]["decision"] for v in tools.VENDORS}
        self.assertEqual(got, {"nube-andes": "RENEGOCIAR", "facturacion-sur": "RENOVAR", "soporte-cordillera": "NO RENOVAR"})

    def test_cache_differs_from_live_and_carries_its_age(self):
        live, cache = tools.fetch("market", "nube-andes"), tools.fetch("market", "nube-andes", source="cache")
        self.assertNotEqual(live["facts"][0]["value"], cache["facts"][0]["value"])
        self.assertEqual(cache["age_days"], 95)

    def test_unknown_vendor_and_dimension(self):
        with self.assertRaises(tools.UnknownVendor):
            tools.fetch("spend", "nadie")
        with self.assertRaises(ValueError):
            tools.fetch("weather", "nube-andes")

    def test_vendor_lookup_ignores_accents_and_case(self):
        self.assertEqual(tools.find_vendor("¿Y FACTURACIÓN SUR?"), "facturacion-sur")
        self.assertIsNone(tools.find_vendor("Acme Corp"))


# ---------------------------------------------------------------------------------------------- faults
class FaultTests(unittest.TestCase):
    def test_each_call_consumes_one_entry_then_behaves_normally(self):
        p = FaultPlan({"a": ["crash", None, "timeout"]})
        self.assertEqual([p.take("a") for _ in range(5)], ["crash", None, "timeout", None, None])
        self.assertEqual(p.calls["a"], 5)

    def test_parse(self):
        p = FaultPlan.parse("market:primary=timeout,ok,crash;synth=overclaim")
        self.assertEqual([p.take("market:primary") for _ in range(3)], ["timeout", None, "crash"])
        self.assertEqual(p.take("synth"), "overclaim")

    def test_unknown_fault_is_rejected(self):
        with self.assertRaises(ValueError):
            FaultPlan({"a": ["meteor"]})

    def test_thread_safe_counting(self):
        p = FaultPlan({"x": ["crash"] * 50})
        ts = [threading.Thread(target=lambda: [p.take("x") for _ in range(50)]) for _ in range(8)]
        [t.start() for t in ts], [t.join() for t in ts]
        self.assertEqual(p.calls["x"], 400)

    def test_random_plans_are_reproducible(self):
        mk = lambda: random_plan(7, 0.5, tools.DIMENSIONS, tools.FALLBACK_DIMENSIONS)  # noqa: E731
        a, b = mk(), mk()
        self.assertEqual(a._plan, b._plan)
        self.assertNotEqual(a._plan, random_plan(8, 0.5, tools.DIMENSIONS, tools.FALLBACK_DIMENSIONS)._plan)

    def test_outage_plan_fails_every_attempt_of_a_dimension(self):
        p = outage_plan(1, 1.0, tools.DIMENSIONS, tools.FALLBACK_DIMENSIONS)
        self.assertEqual(p._plan["contract:primary"], ["crash"] * 3)
        self.assertEqual(outage_plan(1, 0.0, tools.DIMENSIONS, tools.FALLBACK_DIMENSIONS)._plan["contract:primary"], [])


# ------------------------------------------------------------------------------------------- resilience
class WorkerTests(unittest.TestCase):
    def test_healthy_call_takes_one_attempt(self):
        res, ev, _ = worker("")
        self.assertEqual((res["status"], res["attempts"]), ("ok", 1))
        self.assertEqual([e["kind"] for e in ev], ["attempt_ok"])

    def test_retry_recovers_from_each_kind_of_failure(self):
        for fault in ("crash", "timeout", "garbage"):
            res, ev, _ = worker(f"contract:primary={fault}")
            self.assertEqual((res["status"], res["attempts"]), ("ok", 2), fault)
            self.assertEqual(ev[0]["kind"], {"crash": "attempt_error", "timeout": "attempt_timeout",
                                             "garbage": "attempt_invalid"}[fault])

    def test_a_slow_reply_inside_the_timeout_is_not_a_failure(self):
        res, ev, _ = worker("contract:primary=slow")
        self.assertEqual((res["status"], res["attempts"]), ("ok", 1))

    def test_a_timeout_does_not_wait_for_the_hung_call(self):
        plan = FaultPlan.parse("contract:primary=timeout", hang_s=1.0)   # the hung call sleeps 1s; the attempt timeout is 0.05s
        t0 = time.perf_counter()
        run_worker({"task_id": "T1", "dimension": "contract"}, "nube-andes", FAST, plan)
        self.assertLess(time.perf_counter() - t0, 0.8)

    def test_worst_case_latency_matches_the_documented_formula(self):
        """attempts*timeout + backoff*(2**(attempts-1)-1) + timeout for the fallback (market only)."""
        cfg = Config(attempts=3, timeout_s=0.1, backoff_s=0.05)
        expected = 3 * 0.1 + 0.05 * (2 ** 2 - 1) + 0.1
        plan = FaultPlan.parse("market:primary=timeout,timeout,timeout;market:cache=timeout", hang_s=1.0)   # every call hangs
        t0 = time.perf_counter()
        res, _ = run_worker({"task_id": "T1", "dimension": "market"}, "nube-andes", cfg, plan)
        took = time.perf_counter() - t0
        self.assertEqual(res["status"], "unavailable")
        self.assertGreaterEqual(took, expected - 0.01)
        self.assertLess(took, expected + 0.4)

    def test_backoff_doubles(self):
        waits = []
        worker(f"contract:primary={DOWN}", cfg=Config(timeout_s=0.05, backoff_s=0.5), sleep=waits.append)
        self.assertEqual(waits, [0.5, 1.0])         # between attempts 1-2 and 2-3, none after the last

    def test_exhausted_worker_reports_unavailable_instead_of_raising(self):
        res, ev, _ = worker(f"contract:primary={DOWN}")
        self.assertEqual((res["status"], res["attempts"], res["facts"]), ("unavailable", 3, []))
        self.assertEqual(ev[-1]["kind"], "worker_unavailable")

    def test_market_falls_back_to_a_marked_stale_cache(self):
        res, ev, plan = worker(f"market:primary={DOWN}", dim="market")
        self.assertEqual((res["status"], res["source"], res["age_days"]), ("stale", "cache", 95))
        self.assertEqual(plan.calls["market:cache"], 1)
        self.assertIn("fallback_used", [e["kind"] for e in ev])

    def test_other_dimensions_have_no_fallback(self):
        res, _, plan = worker(f"contract:primary={DOWN}")
        self.assertEqual(plan.calls["contract:cache"], 0)
        self.assertEqual(res["status"], "unavailable")

    def test_fallback_can_be_switched_off_and_can_fail_too(self):
        res, _, _ = worker(f"market:primary={DOWN}", dim="market", cfg=Config(timeout_s=0.05, backoff_s=0, use_fallback=False))
        self.assertEqual(res["status"], "unavailable")
        res, _, _ = worker(f"market:primary={DOWN};market:cache=crash", dim="market")
        self.assertEqual((res["status"], res["attempts"]), ("unavailable", 4))

    def test_without_isolation_the_failure_propagates(self):
        with self.assertRaises(WorkerFailed):
            worker(f"contract:primary={DOWN}", cfg=Config(timeout_s=0.05, backoff_s=0, isolate=False))

    def test_validate_result(self):
        good = {"facts": [{"id": "spend.a", "text": "t", "value": 1}]}
        validate_result(good, "spend")
        for bad in (None, {}, {"facts": []}, {"facts": "x"}, {"facts": [{"id": "spend.a", "text": "t"}]},
                    {"facts": [{"id": "contract.a", "text": "t", "value": 1}]},
                    {"facts": [{"id": "spend.a", "text": "t", "value": 1}, {"id": "spend.a", "text": "t", "value": 2}]}):
            with self.assertRaises(InvalidOutput):
                validate_result(bad, "spend")

    def test_config_validation(self):
        for bad in (dict(attempts=0), dict(max_rounds=0), dict(timeout_s=0), dict(backoff_s=-1)):
            with self.assertRaises(ValueError):
                Config(**bad).validate()


# -------------------------------------------------------------------------------------------- agents
class AgentTests(unittest.TestCase):
    def test_planner_chooses_dimensions_from_the_question(self):
        dims = lambda q: [t["dimension"] for t in agents.plan_question(q)["tasks"]]  # noqa: E731
        self.assertEqual(dims("¿Conviene renovar con Nube Andes?"), list(tools.DIMENSIONS))
        self.assertEqual(dims("¿Cuánto gastamos en Nube Andes?"), ["spend"])
        self.assertEqual(dims("¿Hubo caídas en Nube Andes?"), ["reliability"])
        self.assertEqual(dims("¿Cuándo vence el contrato de Nube Andes y qué precio de mercado tiene?"), ["contract", "market"])

    def test_planner_out_of_scope(self):
        self.assertEqual(agents.plan_question("¿Conviene renovar con Acme?")["tasks"], [])
        self.assertEqual(agents.plan_question("¿De qué color es el logo de Nube Andes?")["tasks"], [])

    def test_static_plan_is_the_conservative_superset(self):
        self.assertEqual(len(agents.static_plan("¿Cuánto gastamos en Nube Andes?")["tasks"]), 4)

    # -- the Judge: one test per check
    def setUp(self):
        self.plan = [{"task_id": f"T{i}", "dimension": d} for i, d in enumerate(tools.DIMENSIONS, 1)]
        self.results = []
        for t in self.plan:
            out = tools.fetch(t["dimension"], "nube-andes")
            self.results.append({"task_id": t["task_id"], "dimension": t["dimension"], "status": "ok", "facts": out["facts"],
                                 "attempts": 1, "age_days": None})

    def draft(self, **over):
        d = agents.compose("nube-andes", self.plan, self.results, round_no=1)
        d.update(over)
        return d

    def codes(self, draft, results=None):
        return [i["code"] for i in agents.judge(draft, self.plan, results or self.results)["issues"]]

    def test_judge_passes_an_honest_draft(self):
        v = agents.judge(self.draft(), self.plan, self.results)
        self.assertEqual((v["ok"], v["action"], v["issues"]), (True, "pass", []))

    def test_judge_catches_an_unsupported_claim(self):
        d = self.draft()
        d["claims"].append({"id": "CX", "text": "x", "evidence": [], "value": 1, "stale": False})
        self.assertEqual(self.codes(d), ["unsupported_claim"])

    def test_judge_catches_a_claim_citing_evidence_that_does_not_exist(self):
        d = self.draft()
        d["claims"].append({"id": "CX", "text": "x", "evidence": ["spend.nope"], "value": 1, "stale": False})
        self.assertEqual(self.codes(d), ["unsupported_claim"])

    def test_judge_catches_a_changed_value(self):
        d = self.draft()
        d["claims"][0]["value"] = "2030-01-01"
        self.assertEqual(self.codes(d), ["value_mismatch"])

    def test_judge_catches_stale_data_presented_as_current(self):
        self.results[3] = {**self.results[3], "status": "stale", "age_days": 95}
        d = self.draft()
        for c in d["claims"]:
            c["stale"] = False
        self.assertIn("stale_not_disclosed", self.codes(d))

    def test_judge_catches_a_missing_disclosure_and_a_coverage_gap(self):
        self.results[0] = {**self.results[0], "status": "unavailable", "facts": []}
        d = agents.compose("nube-andes", self.plan, self.results, round_no=1)
        d["unavailable"] = []
        self.assertEqual(sorted(set(self.codes(d))), ["coverage_gap", "missing_disclosure"])

    def test_judge_catches_a_premature_recommendation(self):
        self.results[0] = {**self.results[0], "status": "unavailable", "facts": []}
        d = agents.compose("nube-andes", self.plan, self.results, round_no=1)
        d["recommendation"] = {"decision": "RENOVAR", "issues": 0, "caveats": []}
        self.assertEqual(self.codes(d), ["premature_recommendation"])

    def test_judge_catches_a_recommendation_that_contradicts_the_rule(self):
        d = self.draft()
        d["recommendation"] = {"decision": "RENOVAR", "issues": 0, "caveats": []}
        self.assertEqual(self.codes(d), ["recommendation_mismatch"])

    def test_judge_escalates_when_there_is_no_evidence_at_all(self):
        dead = [{**r, "status": "unavailable", "facts": []} for r in self.results]
        v = agents.judge(agents.compose("nube-andes", self.plan, dead, round_no=1), self.plan, dead)
        self.assertEqual((v["action"], v["issues"][0]["code"]), ("escalate", "no_evidence"))

    def test_an_honest_disclosed_gap_passes_the_judge(self):
        self.results[0] = {**self.results[0], "status": "unavailable", "facts": []}
        d = agents.compose("nube-andes", self.plan, self.results, round_no=1)
        self.assertTrue(agents.judge(d, self.plan, self.results)["ok"])
        self.assertIsNone(d["recommendation"])

    def test_rendered_answer_says_what_is_missing(self):
        self.results[0] = {**self.results[0], "status": "unavailable", "facts": []}
        text = agents.render_answer(agents.compose("nube-andes", self.plan, self.results, round_no=1))
        self.assertIn("NO DISPONIBLE", text)
        self.assertIn("NO la emito", text)


# ----------------------------------------------------------------------------------------------- graph
class GraphTests(unittest.TestCase):
    def test_every_hand_written_scenario_behaves_as_predicted(self):
        for r in run_scenarios():
            self.assertTrue(r["passed"], f"{r['id']} {r['title']}: {r['diffs']} {r['audit']}")

    def test_workers_run_in_parallel(self):
        r = run_parallel(latency_s=0.15, repeats=3)
        self.assertLess(r["graph_median_s"], 0.45 * r["sequential_estimate_s"] + 0.1)
        self.assertGreater(r["speedup"], 2.0)

    def test_the_trace_keeps_every_failed_attempt(self):
        rep = run(Q, faults=FaultPlan.parse("contract:primary=crash;spend:primary=timeout", hang_s=0.2), config=FAST)
        kinds = [(e["node"], e["kind"]) for e in rep.events]
        self.assertIn(("worker:contract", "attempt_error"), kinds)
        self.assertIn(("worker:spend", "attempt_timeout"), kinds)
        self.assertEqual(rep.status, "complete")

    def test_a_failed_worker_does_not_discard_its_siblings(self):
        rep = run(Q, faults=FaultPlan.parse(f"contract:primary={DOWN}"), config=FAST)
        self.assertEqual({r["dimension"]: r["status"] for r in rep.results},
                         {"contract": "unavailable", "spend": "ok", "reliability": "ok", "market": "ok"})
        self.assertEqual(rep.status, "degraded")
        self.assertNotIn("Recomendación: RENEGOCIAR", rep.answer)
        self.assertIn("NO la emito", rep.answer)

    def test_stale_data_is_disclosed_in_the_answer(self):
        rep = run(Q, faults=FaultPlan.parse(f"market:primary={DOWN}"), config=FAST)
        self.assertEqual(rep.status, "degraded")
        self.assertIn("DESACTUALIZADO", rep.answer)

    def test_the_judge_loop_is_bounded(self):
        rep = run(Q, faults=FaultPlan.parse("synth=overclaim,overclaim,overclaim,overclaim,overclaim"), config=FAST)
        self.assertEqual((rep.status, rep.rounds), ("escalated", 3))
        self.assertIn("Derivo este caso a una persona", rep.answer)

    def test_without_the_judge_an_invented_claim_reaches_the_user(self):
        rep = run(Q, faults=FaultPlan.parse("synth=overclaim"), config=Config(timeout_s=0.05, backoff_s=0, use_judge=False))
        self.assertEqual(rep.status, "complete")
        self.assertIn("unsupported_claim", audit(rep, "nube-andes"))     # the auditor, not the system, sees it

    def test_without_isolation_one_dead_worker_kills_the_run(self):
        rep = run(Q, faults=FaultPlan.parse(f"contract:primary={DOWN}"), config=CONFIGS["A naive"], )
        self.assertEqual(rep.status, "failed")
        self.assertIn("WorkerFailed", rep.error)

    def test_planner_failure_falls_back_to_the_static_plan(self):
        rep = run("¿Cuánto gastamos en Nube Andes?", faults=FaultPlan.parse("planner=crash"), config=FAST)
        self.assertEqual((rep.status, len(rep.plan)), ("complete", 4))
        self.assertIn("planner_fallback", [e["kind"] for e in rep.events])

    def test_results_do_not_depend_on_which_worker_finishes_first(self):
        a = run(Q, faults=FaultPlan.parse("contract:primary=slow", slow_s=0.05), config=FAST)
        b = run(Q, faults=FaultPlan.parse("market:primary=slow", slow_s=0.05), config=FAST)
        self.assertEqual(a.answer, b.answer)


class CheckpointTests(unittest.TestCase):
    def test_a_crashed_run_resumes_without_repeating_the_workers(self):
        faults = FaultPlan.parse("synth=crash")
        cp = make_checkpointer(str(Path(tempfile.mkdtemp()) / "cp.sqlite"))
        first = run(Q, faults=faults, config=FAST, checkpointer=cp, thread_id="t")
        self.assertEqual(first.status, "failed")
        self.assertIn("SimulatedCrash", first.error)
        self.assertEqual(len(first.results), 4)                       # the work done before the crash was saved
        before = {k: v for k, v in faults.calls.items() if k.endswith(":primary")}
        second = run(Q, faults=faults, config=FAST, checkpointer=cp, thread_id="t", resume=True)
        after = {k: v for k, v in faults.calls.items() if k.endswith(":primary")}
        self.assertEqual(second.status, "complete")
        self.assertEqual(before, after)                                # no tool was called again
        self.assertEqual(set(before.values()), {1})

    def test_a_resumed_run_gives_the_same_answer_as_an_uninterrupted_one(self):
        clean = run(Q, config=FAST)
        faults = FaultPlan.parse("synth=crash")
        cp = make_checkpointer()
        run(Q, faults=faults, config=FAST, checkpointer=cp, thread_id="t")
        resumed = run(Q, faults=faults, config=FAST, checkpointer=cp, thread_id="t", resume=True)
        self.assertEqual(resumed.answer, clean.answer)

    def test_different_threads_do_not_share_state(self):
        cp = make_checkpointer()
        a = run(Q, config=FAST, checkpointer=cp, thread_id="a")
        b = run("¿Conviene renovar con Facturación Sur?", config=FAST, checkpointer=cp, thread_id="b")
        self.assertNotEqual(a.answer, b.answer)

    def test_a_second_process_on_the_same_file_starts_from_zero(self):
        db = str(Path(tempfile.mkdtemp()) / "cp.sqlite")
        code = ("import sys; from multiagente.service import run, make_checkpointer; "
                "r = run(sys.argv[2], checkpointer=make_checkpointer(sys.argv[1])); print(r.rounds, len(r.results), r.thread_id)")
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent), "PYTHONUTF8": "1"}
        out = [subprocess.run([sys.executable, "-c", code, db, Q], env=env, capture_output=True, text=True, check=True).stdout.split()
               for _ in range(2)]
        self.assertEqual([o[:2] for o in out], [["1", "4"], ["1", "4"]])      # not 2 rounds and 8 results
        self.assertNotEqual(out[0][2], out[1][2])

    def test_a_crashed_run_can_be_resumed_with_the_thread_id_of_its_report(self):
        faults, cp = FaultPlan.parse("synth=crash"), make_checkpointer()
        first = run(Q, faults=faults, config=FAST, checkpointer=cp)
        self.assertEqual(first.status, "failed")
        self.assertEqual(run(Q, faults=faults, config=FAST, checkpointer=cp, thread_id=first.thread_id, resume=True).status, "complete")

    def test_simulated_crash_is_a_runtime_error(self):
        self.assertTrue(issubclass(SimulatedCrash, RuntimeError))


class FrameworkBehaviourTests(unittest.TestCase):
    def test_langgraph_retrypolicy_discards_the_trace_of_failed_attempts(self):
        """This is WHY retries live inside the worker node: with RetryPolicy the failed attempt leaves nothing in state."""
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import RetryPolicy

        class S(TypedDict, total=False):
            events: Annotated[list, operator.add]

        calls = {"n": 0}

        def flaky(state):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("503")
            return {"events": [f"attempt {calls['n']} ok"]}

        g = StateGraph(S)
        g.add_node("flaky", flaky, retry_policy=RetryPolicy(max_attempts=3, initial_interval=0.0, retry_on=RuntimeError))
        g.add_edge(START, "flaky")
        g.add_edge("flaky", END)
        out = g.compile().invoke({"events": []})
        self.assertEqual(calls["n"], 2)                                 # it did retry
        self.assertEqual(out["events"], ["attempt 2 ok"])               # but nothing records the failed first attempt


# -------------------------------------------------------------------------------------------- auditor
class AuditorTests(unittest.TestCase):
    def clean(self) -> Report:
        return run(Q, config=FAST)

    def test_a_clean_answer_has_no_violations(self):
        self.assertEqual(audit(self.clean(), "nube-andes"), [])

    def test_auditor_catches_what_it_is_supposed_to(self):
        def tampered(mutate):
            r = self.clean()
            mutate(r.draft)
            return audit(r, "nube-andes")
        self.assertIn("wrong_value", tampered(lambda d: d["claims"][5].__setitem__("value", 1)))
        self.assertIn("unsupported_claim", tampered(lambda d: d["claims"].append(
            {"id": "X", "text": "t", "evidence": [], "value": 1, "stale": False})))
        self.assertIn("wrong_recommendation", tampered(lambda d: d["recommendation"].__setitem__("decision", "RENOVAR")))
        self.assertIn("silent_gap", tampered(lambda d: d.__setitem__("claims", [c for c in d["claims"] if not c["evidence"][0].startswith("spend")])))
        self.assertIn("mislabelled_status", tampered(lambda d: d["unavailable"].append("market")) )

    def test_only_delivered_answers_are_audited(self):
        rep = run(Q, faults=FaultPlan.parse("synth=overclaim,overclaim,overclaim"), config=FAST)
        self.assertEqual((rep.status, audit(rep, "nube-andes")), ("escalated", []))


class ChaosInvariantTests(unittest.TestCase):
    """Properties that must hold for ANY random faults, checked over many seeds."""

    def test_with_the_full_pipeline_nothing_false_is_ever_delivered_and_nothing_crashes(self):
        for mode in ("independent", "outage"):
            for row in run_chaos(40, (0.3, 0.5), mode):
                if row["config"] == "E +judge":
                    self.assertEqual((row["silent_wrong"], row["failed"]), (0, 0), (mode, row["rate"]))

    def test_each_mechanism_is_pulling_its_weight(self):
        rows = {(r["config"]): r for r in run_chaos(60, (0.3,), "independent")}
        self.assertGreater(rows["A naive"]["failed"], 0.5 * 60)                      # without recovery most runs die
        self.assertEqual(rows["B +isolation"]["failed"], 0)                          # isolation stops the crashes
        self.assertGreater(rows["C +retries"]["complete"], rows["B +isolation"]["complete"])   # retries rescue runs
        self.assertGreater(rows["C +retries"]["silent_wrong"], 0)                    # ...but invented claims get through
        self.assertEqual(rows["E +judge"]["silent_wrong"], 0)                        # ...until the Judge is added

    def test_retries_do_not_help_against_a_correlated_outage(self):
        rows = {r["config"]: r for r in run_chaos(60, (0.3,), "outage")}
        self.assertEqual(rows["B +isolation"]["complete"], rows["C +retries"]["complete"])


if __name__ == "__main__":
    unittest.main()
