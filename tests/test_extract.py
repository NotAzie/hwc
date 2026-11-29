import re

import pytest

from hwc.errors import FormatError
from hwc.llm.extract import extract_code

PAT = re.compile(r"module\s+x\b[\s\S]*endmodule")


def test_picks_matching_block_and_strips_think():
    t = "<think>```verilog\nmodule bad;endmodule\n```</think>\nText\n```verilog\nmodule x; endmodule\n```"
    assert extract_code(t, ("verilog",), PAT).startswith("module x")


def test_truncated_reply_is_reported():
    with pytest.raises(FormatError, match="truncated"):
        extract_code("```verilog\nmodule x;\n", ("verilog",), PAT)


def test_unfenced_fallback():
    assert "endmodule" in extract_code("module x; endmodule", ("verilog",), PAT)