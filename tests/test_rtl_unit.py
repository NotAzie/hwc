import json

import pytest
from pydantic import ValidationError

from hwc.core.sandbox import run_python_sandboxed
from hwc.domains.rtl.gates import _coverage_problem, parse_iverilog, parse_stat_json, parse_verilator
from hwc.domains.rtl.prompts import EXAMPLE_SPEC_YAML
from hwc.domains.rtl.spec import Verification
from hwc.domains.rtl.stimulus import Cycle, random_segments
from hwc.domains.rtl.testbench import render_testbench
from hwc.errors import SpecError
from hwc.spec.loader import parse_spec_text


@pytest.fixture
def spec():
    return parse_spec_text(EXAMPLE_SPEC_YAML)


def test_example_spec_valid(spec):
    assert spec.name == "counter4" and spec.behavior.kind == "sequential"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda y: y.replace("kind: sequential", "kind: combinational"),  # comb must not have clock
        lambda y: y.replace("name: en,", "name: clk,"),  # duplicate with implicit clock
        lambda y: y.replace("expect: {count: 0}", "expect: {count: 99}"),  # does not fit 4 bits
        lambda y: y.replace("width: 4", "width: 4, bogus: 1"),  # unknown field
    ],
)
def test_invalid_specs_rejected(mutate):
    with pytest.raises(SpecError):
        parse_spec_text(mutate(EXAMPLE_SPEC_YAML))


def test_duplicate_yaml_keys_rejected():
    with pytest.raises(SpecError, match="duplicate"):
        parse_spec_text(EXAMPLE_SPEC_YAML.replace("name: counter4", "name: counter4\nname: other", 1))


def test_verification_requires_checked_cycles():
    with pytest.raises(ValidationError):
        Verification(acceptance_vectors=0)
    with pytest.raises(ValidationError):
        Verification(random={"vectors": 0}, directed=[{"steps": [{"inputs": {}}]}])


def test_coverage_guard_rejects_unchecked_outputs(spec):
    no_check = Cycle(inputs={}, check=False, expect={"count": 0}, mask={"count": 0}, tag="x")
    dont_care = Cycle(inputs={}, check=True, expect={"count": 0}, mask={"count": 0}, tag="x")
    checked = Cycle(inputs={}, check=True, expect={"count": 0}, mask={"count": 15}, tag="x")
    assert "no checked cycles" in (_coverage_problem(spec, [no_check]) or "")
    assert "don't-care" in (_coverage_problem(spec, [dont_care]) or "")
    assert _coverage_problem(spec, [checked]) is None


def test_random_stimulus_deterministic(spec):
    a = [s.steps for s in random_segments(spec, 5, 50)]
    assert a == [s.steps for s in random_segments(spec, 5, 50)]
    assert a != [s.steps for s in random_segments(spec, 6, 50)]


def test_testbench_contract(spec):
    tb = render_testbench(spec, stim_file="stim.txt", n_cycles=10, with_params=True)
    assert "counter4 hwc_dut" in tb and "HWC_RESULT" in tb and "@(negedge clk)" in tb
    fscanf = next(ln for ln in tb.splitlines() if "$fscanf" in ln)
    assert fscanf.count("%h") == 1 + 1 + 1 + 2  # en, rst_n, chk, (exp,mask) for count


def test_parsers():
    vl = "%Warning-LATCH: x.v:3:1: Latch inferred\n%Warning-WIDTH: x.v:4: width\n%Error: x.v:9:2: syntax error"
    d = parse_verilator(vl)
    assert [x.severity.value for x in d] == ["error", "warning", "error"]
    assert parse_iverilog("x.v:5: error: bad thing")[0].message == "bad thing"
    stat = json.dumps({"design": {"num_cells": 10, "num_cells_by_type": {"$_AND_": 6, "$_DFF_PN0_": 4}}})
    assert parse_stat_json(stat, "top") == {"cells": 10.0, "flops": 4.0, "comb_cells": 6.0}


def test_sandbox_blocks_escape_and_runs_model():
    bad = run_python_sandboxed("import os\n", "result = 1", {})
    assert not bad.ok and "not allowed" in bad.error
    bad2 = run_python_sandboxed("x = ().__class__\n", "result = 1", {})
    assert not bad2.ok
    ok = run_python_sandboxed("class Model:\n    def __init__(self, p): self.c = 0\n", "result = ns['Model']({}).c", {})
    assert ok.ok and ok.value == 0
    loop = run_python_sandboxed("while True: pass\n", "result = 1", {}, timeout_s=3, cpu_s=2)
    assert not loop.ok