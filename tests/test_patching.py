import pytest

from hwc.core.patching import apply_edit_blocks, parse_edit_blocks
from hwc.errors import PatchError

SRC = "module m;\n  assign y = a & b;\n  assign z = a | b;\nendmodule\n"


def blk(s, r):
    return f"<<<<<<< SEARCH\n{s}\n=======\n{r}\n>>>>>>> REPLACE"


def test_exact_apply():
    out = apply_edit_blocks({"m.v": SRC}, parse_edit_blocks(blk("  assign y = a & b;", "  assign y = a ^ b;")), "m.v")
    assert "a ^ b" in out["m.v"] and "a | b" in out["m.v"]


def test_whitespace_tolerant():
    out = apply_edit_blocks({"m.v": SRC}, parse_edit_blocks(blk("assign y = a & b;", "assign y = 0;")), "m.v")
    assert "assign y = 0;" in out["m.v"]


def test_not_found_and_ambiguous():
    with pytest.raises(PatchError):
        apply_edit_blocks({"m.v": SRC}, parse_edit_blocks(blk("nope", "x")), "m.v")
    with pytest.raises(PatchError):
        apply_edit_blocks({"m.v": "a\na\n"}, parse_edit_blocks(blk("a", "b")), "m.v")


def test_unterminated():
    with pytest.raises(PatchError):
        parse_edit_blocks("<<<<<<< SEARCH\nfoo\n=======\nbar")