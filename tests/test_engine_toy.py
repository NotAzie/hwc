import pytest

from hwc.config import BudgetConfig, HWCConfig
from hwc.core.ledger import Ledger
from hwc.core.loop import Engine
from hwc.core.registry import get_plugin
from hwc.core.types import RunStatus, StopReason
from hwc.domains.toy.plugin import ToySpec
from hwc.llm.scripted import ScriptedLLM
from hwc.spec.loader import parse_spec_text

SPEC = """
schema_version: "1"
name: add8
domain: toy
inputs: {a: 8, b: 8}
outputs: {s: 8, cout: 1}
rules: ["s is the low 8 bits of a+b", "cout is the carry out"]
directed:
  - {inputs: {a: 255, b: 1}, expect: {s: 0, cout: 1}}
optimization:
  objectives: [{metric: ast_nodes, direction: minimize}]
  max_iterations: 1
"""
GOLDEN = "```python\ndef golden(inputs):\n    t = inputs['a'] + inputs['b']\n    return {'s': t & 255, 'cout': t >> 8}\n```"
BAD = "```python\ndef design(inputs):\n    t = inputs['a'] + inputs['b']\n    return {'s': t & 255, 'cout': 0}\n```"
GOOD = "```python\ndef design(inputs):\n    t = inputs['a'] + inputs['b']\n    return {'s': t & 255, 'cout': (t >> 8) & 1}\n```"


def patch(old, new):
    return f"<<<<<<< SEARCH\n{old}\n=======\n{new}\n>>>>>>> REPLACE"


def run(tmp_path, responses, cfg=None):
    llm = ScriptedLLM(responses)
    eng = Engine(get_plugin("toy"), llm, cfg or HWCConfig(), tmp_path / "run")
    return eng.run(parse_spec_text(SPEC)), llm


def test_toy_spec_rejects_invalid_widths_and_empty_verification():
    base = {"name": "t", "domain": "toy", "inputs": {"a": 1}, "outputs": {"y": 1}, "rules": ["r"]}
    with pytest.raises(ValueError):
        ToySpec.model_validate({**base, "inputs": {"a": 0}})
    with pytest.raises(ValueError):
        ToySpec.model_validate({**base, "outputs": {"y": -3}})
    with pytest.raises(ValueError):
        ToySpec.model_validate({**base, "random_vectors": 0, "acceptance_vectors": 0})


def test_repair_then_optimize_is_accepted(tmp_path):
    fix = patch("    return {'s': t & 255, 'cout': 0}", "    return {'s': t & 255, 'cout': (t >> 8) & 1}")
    opt = patch("    return {'s': t & 255, 'cout': (t >> 8) & 1}", "    return {'s': t, 'cout': t >> 8}")
    res, llm = run(tmp_path, [GOLDEN, BAD, fix, opt])
    assert res.status == RunStatus.VERIFIED and res.stop_reason == StopReason.OPT_MAX_ITERATIONS
    assert res.metrics["ast_nodes"] < res.baseline_metrics["ast_nodes"]
    assert len(llm.calls) == 4 and "not formally verified" in res.confidence
    assert Ledger.verify(tmp_path / "run" / "ledger.jsonl")[0]


def test_broken_optimization_is_rejected_ratchet(tmp_path):
    wrong = patch("    return {'s': t & 255, 'cout': (t >> 8) & 1}", "    return {'s': t & 127, 'cout': (t >> 8) & 1}")
    res, _ = run(tmp_path, [GOLDEN, GOOD, wrong])
    assert res.status == RunStatus.VERIFIED
    assert res.metrics["ast_nodes"] == res.baseline_metrics["ast_nodes"]  # reverted to last-known-good
    decisions = [r["data"] for r in Ledger.read(tmp_path / "run" / "ledger.jsonl") if r["type"] == "decision" and r["data"]["phase"] == "optimize"]
    assert decisions and not decisions[0]["accepted"]


def test_unfixable_design_fails_cleanly(tmp_path):
    still_bad = patch("'cout': 0}", "'cout': 1}")
    res, _ = run(tmp_path, [GOLDEN, BAD, still_bad], HWCConfig(budget=BudgetConfig(max_iterations=2, plateau_patience=5)))
    assert res.status == RunStatus.FAILED and res.stop_reason == StopReason.MAX_ITERATIONS
    assert (tmp_path / "run" / "last_candidate" / "design.py").exists()


def test_patch_failure_falls_back_to_full_file(tmp_path):
    res, llm = run(tmp_path, [GOLDEN, BAD, patch("this text does not exist", "x"), GOOD, patch("zzz", "y")])
    assert res.status == RunStatus.VERIFIED  # repair needed a whole-file fallback; failed opt patch -> rejected


def test_config_errors_are_hwc_errors(tmp_path):
    from hwc.config import load_config
    from hwc.errors import HWCError

    with pytest.raises(HWCError, match="cannot read config"):
        load_config(tmp_path / "missing.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("x = [\n")
    with pytest.raises(HWCError, match="invalid TOML"):
        load_config(bad)