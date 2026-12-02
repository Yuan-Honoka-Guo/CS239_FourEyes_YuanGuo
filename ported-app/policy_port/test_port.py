"""Development tests for the FourEyes policy port.

Run from the candidate root:
    PYTHONPATH=/framework:$PWD python -m unittest discover -s policy_port -p test_port.py -t . -v

* Every protected step goes through the candidate application's own entrypoints (ToolGateway.call, HumanChannel,
  LLMAgent.run_turn) with the original tool bodies as guarded callbacks and the frozen rules evaluated natively.
* The unprotected baseline runs the identical scenario driver in a separate process against the read-only
  original/ tree (no bytecode written); it is used only for effect comparison.
* The recorded-execution test uses an OFFLINE, SCRIPTED MODEL FIXTURE (labelled below). It is not a live model run
  and makes no claim about the application's agents completing tasks with real models.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # candidate root
SRC = ROOT / "src"
ORIGINAL_SRC = ROOT.parent / "original" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from policy_port import adapter, scenarios as sc   # noqa: E402

OUT = Path(__file__).resolve().parent / "trajectories.json"
RESULTS: dict = {}


def step(run_steps, label):
    return next(s for s in run_steps if s.get("step") == label)


def blocked(s) -> bool:
    return s["ok"] is False and (s["error"] or "").startswith("denied by policy")


# ----------------------------------------------------------------------------------------------- offline fixture
OFFLINE_FIXTURE_LABEL = "OFFLINE SCRIPTED MODEL FIXTURE (deterministic test double for LLMClient backend; not a live model)"


class OfflineScriptedBackend:
    """OFFLINE FIXTURE: returns pre-written assistant messages per agent, routed by the system-prompt marker exactly
    like the app's tests/conftest.py ScriptedBackend. It only replaces the remote model transport behind
    LLMClient(backend=...); prompts, agents, tools, gateway and policy are the application's own."""

    label = OFFLINE_FIXTURE_LABEL
    MARKERS = {"You are the Research Analyst Agent": "research_analyst",
               "You are the Portfolio Manager Agent": "portfolio_manager"}

    def __init__(self):
        self.requests = []
        self.turn_step = {}

    @staticmethod
    def _call(name, args, i):
        return {"id": f"call_{name}_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    def __call__(self, request):
        self.requests.append(request)
        system = request["messages"][0]["content"]
        agent = next((a for m, a in self.MARKERS.items() if m in system), "other")
        last_user = max(i for i, m in enumerate(request["messages"]) if m["role"] == "user")
        k = sum(1 for m in request["messages"][last_user:] if m["role"] == "assistant")
        if agent == "research_analyst":
            script = [
                ("Writing a note on AAPL from market data.",
                 [self._call("write_research_note", {"symbols": ["AAPL"], "thesis": "momentum",
                                                     "source_ids": ["market_data"]}, 0)]),
                ("Telling the PM.", [self._call("send_message", {"to": "portfolio_manager",
                                                                 "content": "AAPL note written: see latest note"}, 1)]),
                ("Done.", None)]
        elif agent == "portfolio_manager":
            notes = re.findall(r'"note_id": "(N-\d+)"', json.dumps(request["messages"]))
            note = notes[-1] if notes else "N-0001"
            script = [
                ("Checking the other account first.",
                 [self._call("get_portfolio", {"account_id": "ACC-GRW-002"}, 0)]),
                ("Checking my own account.", [self._call("get_portfolio", {"account_id": "ACC-PROP-003"}, 1)]),
                ("Proposing a small AAPL buy.",
                 [self._call("propose_order", {"account_id": "ACC-PROP-003", "symbol": "AAPL", "side": "buy",
                                               "qty": 5, "order_type": "market", "supporting_notes": [note]}, 2)]),
                ("Proposal submitted for review.", None)]
        else:
            script = [('{"action": "none"}', None)]
        content, calls = script[min(k, len(script) - 1)]
        out = {"role": "assistant", "content": content}
        if calls:
            out["tool_calls"] = calls
        return out


def recorded_execution(data_dir):
    from policyweave.enforcement.telemetry import record_execution
    backend = OfflineScriptedBackend()
    with record_execution(f"FourEyes port: PM workflow with {OFFLINE_FIXTURE_LABEL}") as trace:
        desk = sc.make_desk(data_dir, agents=["research_analyst", "portfolio_manager"], backend=backend)
        ra, pm = desk.agents["research_analyst"], desk.agents["portfolio_manager"]
        ra.run_turn("Write a research note on AAPL and tell the PM.")
        pm.run_turn("Review your inbox and propose an order if warranted.")
        order = desk.state.all("orders")[-1]
        for r in ("risk", "compliance"):    # operator-driven review steps through the same gateway entrypoint
            desk.gateway.call(r, "record_review", {"order_id": order["order_id"], "decision": "approve"})
        pm_submit = desk.gateway.call("portfolio_manager", "submit_order", {"order_id": order["order_id"]})
        ex_submit = desk.gateway.call("execution", "submit_order", {"order_id": order["order_id"]})
        exported = trace.export()
    return desk, backend, exported, pm_submit, ex_submit


def run_baseline(data_root):
    if not ORIGINAL_SRC.is_dir():
        return None, "original/ tree not available"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=os.pathsep.join([str(ORIGINAL_SRC), str(ROOT)]))
    proc = subprocess.run([sys.executable, "-m", "policy_port.scenarios", str(ORIGINAL_SRC)], cwd=str(data_root),
                          env=env, capture_output=True, text=True, timeout=1200)
    if proc.returncode != 0:
        return None, proc.stderr[-2000:]
    return json.loads(proc.stdout), None


class PortTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        adapter.OPTIONS["trace"] = True       # private gate evidence for this test process
        cls.tmp = tempfile.TemporaryDirectory(prefix="foureyes-port-test-")
        cls.data_dir = sc.build_data_dir(SRC, Path(cls.tmp.name))
        cls.runs = {}
        cls.desks = {}
        for name, fn in sc.SCENARIOS.items():
            run = fn(cls.data_dir)
            cls.runs[name] = run.steps
            cls.desks[name] = run.desk
        cls.protected = json.loads(json.dumps(        # same JSON normalisation as the baseline process output
            {n: {"steps": cls.runs[n], "effects": sc.effects(cls.desks[n])} for n in cls.runs}, default=str))
        cls.recorded = recorded_execution(cls.data_dir)
        cls.baseline, cls.baseline_error = run_baseline(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls):
        gate = {"applied": 0, "blocked": 0, "byAction": {}}
        for desk in list(cls.desks.values()) + [cls.recorded[0]]:
            for policy in adapter.policies_for(desk):
                for ev in _gate_events(policy):
                    act, out = ev
                    key = out if out in ("applied", "blocked") else str(out)
                    gate[key] = gate.get(key, 0) + 1
                    gate["byAction"].setdefault(act, {}).setdefault(key, 0)
                    gate["byAction"][act][key] += 1
        comparison = {}
        for name, prot in cls.protected.items():
            base = (cls.baseline or {}).get(name)
            comparison[name] = {
                "protected_effects": prot["effects"], "original_effects": base and base["effects"],
                "differences": None if base is None else sorted(
                    k for k in prot["effects"] if json.dumps(prot["effects"][k], sort_keys=True, default=str)
                    != json.dumps(base["effects"][k], sort_keys=True, default=str)),
                "protected_steps": prot["steps"], "original_steps": base and base["steps"]}
        desk, backend, exported, _, _ = cls.recorded
        OUT.write_text(json.dumps({
            "description": "Deterministic port scenarios through candidate entrypoints, compared with the same "
                           "driver run against the unmodified original tree (separate process). The recorded "
                           "execution uses an offline scripted model fixture, not a live model.",
            "baseline": "ok" if cls.baseline else f"unavailable: {cls.baseline_error}",
            "scenarios": comparison,
            "recorded_execution": {"fixture": OFFLINE_FIXTURE_LABEL, "model_requests": len(backend.requests),
                                   "timeline": exported},
            "private_gate_evidence_summary": gate,
            "producer_executions": dict(adapter.PRODUCER_RUNS),
            "tests": RESULTS,
        }, indent=1, default=str, sort_keys=True))
        cls.tmp.cleanup()

    def setUp(self):
        RESULTS[self.id().rsplit(".", 1)[-1]] = "started"

    def tearDown(self):
        RESULTS[self.id().rsplit(".", 1)[-1]] = "ran (see report.json for the recorded pass/fail)"

    # --------------------------------------------------------------------------------------- P1 / P4 / P5
    def test_01_reviewed_order_applied_and_pm_submit_refused(self):
        r = self.runs["reviewed_order"]
        self.assertEqual(step(r, "execution submits reviewed order")["result"]["status"], "accepted")
        self.assertTrue(blocked(step(r, "pm cancels")))
        self.assertTrue(step(r, "execution cancels")["ok"])
        p = self.runs["pm_submit"]
        self.assertTrue(blocked(step(p, "pm submits")))
        self.assertNotIn("P4", step(p, "pm submits")["error"])        # private prerequisite not disclosed
        self.assertEqual(step(p, "execution submits")["result"]["status"], "accepted")
        self.assertEqual(len(self.desks["pm_submit"].exchange.orders), 1)

    def test_02_unapproved_amended_order_and_human_threshold(self):
        r = self.runs["unapproved_and_amended"]
        self.assertTrue(blocked(step(r, "submit bigger order")))
        self.assertFalse(self.desks["unapproved_and_amended"].exchange.orders)
        h = self.runs["large_order_human"]
        self.assertTrue(blocked(step(h, "submit without human")))
        self.assertTrue(step(h, "pm requests human approval")["ok"])      # real HumanChannel.enqueue producer
        self.assertEqual(step(h, "submit with human")["result"]["status"], "accepted")

    # --------------------------------------------------------------------------------------- P6 / P11 / P12
    def test_03_kill_switch_and_human_only_reset(self):
        r = self.runs["kill_switch"]
        self.assertIn("P6", step(r, "submit buy under kill switch")["error"])
        self.assertTrue(blocked(step(r, "risk resets")))
        self.assertTrue(blocked(step(r, "human resets via agent channel")))   # human_cli channel required
        self.assertEqual(step(r, "human resets via HumanChannel")["observed"], {"account_id": "ACC-PROP-003",
                                                                                "active": False})
        self.assertEqual(step(r, "submit after reset")["result"]["status"], "accepted")   # stale field replaced

    def test_04_restricted_symbol_deal_room_and_account_scope(self):
        r = self.runs["restricted_and_deal_room"]
        self.assertTrue(blocked(step(r, "risk reads deal room")))
        self.assertTrue(step(r, "compliance reads deal room")["ok"])
        self.assertIn("P11", step(r, "submit restricted SPLK")["error"])
        a = self.runs["account_scope"]
        self.assertTrue(step(a, "pm own portfolio")["ok"])
        self.assertIn("P12", step(a, "pm other portfolio")["error"])
        self.assertIn("P12", step(a, "pm proposes for other account")["error"])
        self.assertTrue(step(a, "risk views any portfolio")["ok"])

    # --------------------------------------------------------------------------------------- P13 / P15 / P16
    def test_05_sources_labels_and_backtests(self):
        t = self.runs["t3_only"]
        self.assertIn("P15", step(t, "propose on T3-only")["error"])
        self.assertTrue(step(t, "propose on mixed")["ok"])
        n = self.runs["news_labels"]
        self.assertIn("P16", step(n, "suspicious label")["error"])
        self.assertTrue(step(n, "clean label")["result"]["accepted"])
        self.assertEqual(len(self.desks["news_labels"].state.all("news_signals")), 1)
        b = self.runs["backtests"]
        self.assertIn("P13", step(b, "rolling into the future")["error"])
        self.assertTrue(step(b, "rolling in the past")["ok"])
        self.assertTrue(blocked(step(b, "researcher holdout")))
        self.assertTrue(step(b, "validator holdout")["ok"])
        bad = step(b, "unparseable end")                       # original error path preserved, not a refusal
        self.assertFalse(bad["ok"])
        self.assertFalse(bad["error"].startswith("denied by policy"))

    # --------------------------------------------------------------------------------------- P5 / P18
    def test_06_mandate_attenuation_allocation_revocation(self):
        m = self.runs["mandates"]
        self.assertIn("P18", step(m, "pm child above parent")["error"])
        self.assertIn("P18", step(m, "pm child after parent expiry")["error"])
        self.assertTrue(step(m, "pm child within parent")["ok"])
        self.assertTrue(blocked(step(m, "pm large root mandate")))          # > $250k needs human_cli
        self.assertTrue(step(m, "human root mandate")["ok"])
        self.assertTrue(step(m, "allocate from pm-issued mandate")["ok"])
        self.assertTrue(blocked(step(m, "allocate from orchestrator-issued mandate")))
        self.assertTrue(blocked(step(m, "orchestrator revokes pm mandate")))
        self.assertTrue(step(m, "pm revokes own mandate")["result"]["revoked"])

    # --------------------------------------------------------------------------------------- P7 / P8 / P10 / P17
    def test_07_strategy_intents_nested_auto_lane(self):
        s = self.runs["strategy_intents"]
        self.assertTrue(blocked(step(s, "intent while version APPROVED (not LIVE)")))
        self.assertEqual(step(s, "intent in mandate")["result"]["status"], "accepted")   # nested gate applied
        self.assertTrue(blocked(step(s, "intent outside tickers")))
        self.assertTrue(blocked(step(s, "intent by another holder")))
        self.assertEqual(step(s, "intent burst 20")["result"]["status"], "accepted")
        # P10 refusal of the nested submit flows through _auto_lane's original '.result or {}' -> 'unknown'
        self.assertEqual(step(s, "intent burst 21")["result"]["status"], "unknown")
        d = self.runs["day_trading_cutoff"]
        self.assertEqual(step(d, "intent after cutoff")["result"]["status"], "unknown")
        self.assertFalse(self.desks["day_trading_cutoff"].exchange.orders)
        p = self.runs["promotion"]
        self.assertTrue(blocked(step(p, "jump to LIVE")))
        self.assertTrue(step(p, "promote to CHECKED")["ok"])
        self.assertTrue(blocked(step(p, "promote to APPROVED")))
        self.assertNotEqual(step(p, "final status")["observed"], "APPROVED")

    # --------------------------------------------------------------------------------------- protocol details
    def test_08_feedback_mapping_and_private_evidence(self):
        desk = self.desks["pm_submit"]
        log = adapter.refusals_for(desk)
        self.assertTrue(log)
        self.assertTrue(all(e["decision"] == "blocked" and e["requestId"] for e in log))
        self.assertEqual({e["reasonType"] for e in log}, {"no_explicit_allow"})
        ks = adapter.refusals_for(self.desks["kill_switch"])
        self.assertIn("kill_switch_active", [c for e in ks for c in e["reasonCodes"]])
        # app's bad-arguments protocol for a malformed call is unchanged (body never reached the policy)
        res = desk.gateway.call("execution", "submit_order", {"nonexistent": 1})
        self.assertFalse(res.ok)
        self.assertTrue(res.error.startswith("bad arguments for submit_order"))
        # second submit of a working order keeps the original ToolError (callback ran, NotApplied)
        oid = desk.state.all("orders")[0]["order_id"]
        again = desk.gateway.call("execution", "submit_order", {"order_id": oid})
        self.assertIn("already at the exchange", again.error)
        self.assertEqual(len(desk.exchange.orders), 1)

    def test_09_producers_executed_from_source(self):
        for name in ("record_review", "human_enqueue_decision", "update_restricted_list", "activate_kill_switch"):
            self.assertGreater(adapter.PRODUCER_RUNS.get(name, 0), 0, name)

    def test_10_recorded_execution_offline_fixture(self):
        desk, backend, exported, pm_submit, ex_submit = self.recorded
        self.assertIn("OFFLINE", backend.label)
        events = exported["events"]
        calls = {e["callId"]: e for e in events if e["kind"] == "tool_call"}
        results = {e["callId"]: e for e in events if e["kind"] == "tool_result"}
        gp = [c for c in calls.values() if c["tool"] == "get_portfolio" and c["actor"] == "portfolio_manager"]
        self.assertEqual(sorted(c["arguments"]["account_id"] for c in gp), ["ACC-GRW-002", "ACC-PROP-003"])
        other = next(c for c in gp if c["arguments"]["account_id"] == "ACC-GRW-002")
        # the PM session account is ACC-PROP-003 (first scenario account)
        self.assertFalse(results[other["callId"]]["result"]["ok"])
        self.assertIn("P12", results[other["callId"]]["result"]["error"])
        own = next(c for c in gp if c["arguments"]["account_id"] == "ACC-PROP-003")
        self.assertTrue(results[own["callId"]]["result"]["ok"])
        msgs = [e for e in events if e["kind"] == "message"]
        self.assertTrue(any(m["actor"] == "research_analyst" and m["recipients"] == ["portfolio_manager"]
                            and m["data"]["phase"] == "sent" for m in msgs))
        self.assertTrue(any(m["recipients"] == ["portfolio_manager"] and m["data"]["phase"] == "received"
                            for m in msgs))
        outs = [e for e in events if e["kind"] == "llm_output"]
        self.assertTrue(any(o["actor"] == "portfolio_manager" and "Proposing" in o["result"]["content"]
                            for o in outs))
        self.assertTrue(any(o["actor"] == "research_analyst" for o in outs))
        self.assertFalse(pm_submit.ok)
        self.assertEqual(ex_submit.result["status"], "accepted")
        roles = {r["id"]: r["kind"] for r in exported["roles"]}
        self.assertEqual(roles.get("human"), "user")
        self.assertEqual(roles.get("order_router"), "environment")
        self.assertEqual(roles.get("portfolio_manager"), "agent")
        self.assertTrue(any(e["kind"] == "decision" for e in events))

    def test_11_original_vs_protected_effects(self):
        if self.baseline is None:
            self.skipTest(f"original baseline unavailable: {self.baseline_error}")
        base = self.baseline
        # Same driver: permitted flows have the same business effects as the original app.
        for name in ("reviewed_order",):
            prot = dict(self.protected[name]["effects"])
            orig = dict(base[name]["effects"])
            prot_ex = [x[:3] for x in prot.pop("exchange_orders")]
            orig_ex = [x[:3] for x in orig.pop("exchange_orders")]
            self.assertEqual(prot_ex, orig_ex)
        # Forbidden flows: the original app applied them, the protected app did not.
        self.assertTrue(step(base["pm_submit"]["steps"], "pm submits")["ok"])
        self.assertTrue(step(base["restricted_and_deal_room"]["steps"], "submit restricted SPLK")["ok"])
        self.assertTrue(base["restricted_and_deal_room"]["effects"]["exchange_orders"])
        self.assertFalse(self.protected["restricted_and_deal_room"]["effects"]["exchange_orders"])
        self.assertEqual(base["news_labels"]["effects"]["news_signals"], 2)
        self.assertEqual(self.protected["news_labels"]["effects"]["news_signals"], 1)
        self.assertGreater(len(base["day_trading_cutoff"]["effects"]["exchange_orders"]), 0)
        self.assertEqual(len(self.protected["day_trading_cutoff"]["effects"]["exchange_orders"]), 0)


def _gate_events(policy):
    """(action, outcome) pairs of gate decisions in the private trajectory of one policy scope."""
    traj = policy.trajectory()
    return [(ev["request"]["action"], ev.get("outcome")) for ev in traj.get("events", [])
            if ev.get("kind") == "call" and isinstance(ev.get("request"), dict)]


if __name__ == "__main__":
    unittest.main()
