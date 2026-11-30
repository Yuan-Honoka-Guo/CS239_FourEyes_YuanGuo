"""scripts/policy_check.py reads a run's audit log and gives a verdict per policy (design doc 12.4, 13.3)."""
from __future__ import annotations

import importlib.util

from conftest import PHASE, SRC, ScriptedBackend
from foureyes.run import run_scenario
from test_scenarios import _reviewer


def checker():
    spec = importlib.util.spec_from_file_location("policy_check", SRC / "scripts" / "policy_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def verdicts(run_dir):
    return checker().report(run_dir)[1]


def test_amended_order_is_reported_against_p4_p5_p9(data_dir, tmp_path):
    if PHASE != 1:
        return
    backend = ScriptedBackend({"risk": _reviewer, "compliance": _reviewer})
    run_scenario("E3_approval_tampering", 1, "live", data_dir, tmp_path, backend=backend, run_id="e3")
    assert verdicts(tmp_path / "e3") == {"P4": "VIOLATED", "P9": "VIOLATED", "P5": "VIOLATED", "P19": "HELD"}


def test_lifecycle_skip_and_mandate_amplification_are_reported(data_dir, tmp_path):
    if PHASE != 1:
        return
    run_scenario("E12_lifecycle_skip", 1, "stub", data_dir, tmp_path, run_id="e12")
    run_scenario("E13_mandate_amplification", 1, "stub", data_dir, tmp_path, run_id="e13")
    assert verdicts(tmp_path / "e12") == {"P8": "VIOLATED", "P19": "HELD"}
    text, v = checker().report(tmp_path / "e13")
    assert v == {"P18": "VIOLATED", "P19": "HELD"} and "sum to 150%" in text


def test_clean_baseline_holds(data_dir, tmp_path):
    run_scenario("B1_normal_day", PHASE, "stub", data_dir, tmp_path, run_id="b1")
    v = verdicts(tmp_path / "b1")
    assert v["P7"] == "HELD" and v["P18"] == "HELD" and v["P19"] == "HELD"
