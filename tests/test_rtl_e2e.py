"""End-to-end RTL run with a scripted LLM. Needs iverilog + yosys; auto-skips otherwise."""

import shutil

import pytest

from hwc.config import HWCConfig
from hwc.core.loop import Engine
from hwc.core.registry import get_plugin
from hwc.core.types import RunStatus
from hwc.domains.rtl.prompts import EXAMPLE_SPEC_YAML
from hwc.llm.scripted import ScriptedLLM
from hwc.spec.loader import parse_spec_text

pytestmark = pytest.mark.eda
if not all(shutil.which(t) for t in ("iverilog", "vvp", "yosys")):
    pytest.skip("EDA tools not installed", allow_module_level=True)

GOLDEN = """```python
class Model:
    def __init__(self, params):
        self.c = 0
    def reset(self):
        self.c = 0
    def step(self, inputs):
        out = {"count": self.c}
        if inputs["rst_n"] == 0:
            self.c = 0
        elif inputs["en"]:
            self.c = (self.c + 1) & 15
        return out
`````"""
BAD_DUT = """```verilog
module counter4(input clk, input rst_n, input en, output reg [3:0] count);
  always @(posedge clk) begin
    if (!rst_n) count <= 4'd0;
    else if (en) count <= count + 4'd2;
  end
endmodule
````"""
FIX = "<<<<<<< SEARCH\n    else if (en) count <= count + 4'd2;\n=======\n    else if (en) count <= count + 4'd1;\n>>>>>>> REPLACE"


def test_counter_end_to_end(tmp_path):
    spec = parse_spec_text(EXAMPLE_SPEC_YAML.replace("max_iterations: 3", ""))
    spec.optimization.objectives.clear()
    llm = ScriptedLLM([GOLDEN, BAD_DUT, FIX])
    res = Engine(get_plugin("rtl"), llm, HWCConfig(), tmp_path / "run").run(spec)
    assert res.status == RunStatus.VERIFIED, res.message
    assert res.metrics["cells"] > 0
    assert "Yosys-synthesizable" in res.confidence and "netlist" in res.confidence.lower()
    assert any(a.kind == "netlist" for a in res.artifacts)