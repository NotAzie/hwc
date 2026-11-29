"""SEARCH/REPLACE edit blocks (patch-first repair), with whitespace-tolerant matching."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from ..errors import PatchError
from ..llm.extract import strip_reasoning


@dataclass(frozen=True)
class EditBlock:
    file: str | None
    search: str
    replace: str


def parse_edit_blocks(text: str) -> list[EditBlock]:
    blocks: list[EditBlock] = []
    state, file = "idle", None
    s: list[str] = []
    r: list[str] = []
    for ln in strip_reasoning(text).splitlines():
        st = ln.strip()
        if state == "idle":
            if re.fullmatch(r"<{5,9} SEARCH", st):
                state, s, r = "search", [], []
            elif st.upper().startswith("FILE:"):
                file = st[5:].strip().strip("`") or None
        elif state == "search":
            if re.fullmatch(r"={5,9}", st):
                state = "replace"
            else:
                s.append(ln)
        else:
            if re.fullmatch(r">{5,9} REPLACE", st):
                blocks.append(EditBlock(file, "\n".join(s), "\n".join(r)))
                state, file = "idle", None
            else:
                r.append(ln)
    if state != "idle":
        raise PatchError("unterminated SEARCH/REPLACE block")
    return blocks


def _fuzzy(text: str, b: EditBlock) -> str | None:
    t_lines = text.split("\n")
    s_lines = [x.strip() for x in b.search.split("\n")]
    while s_lines and not s_lines[0]:
        s_lines.pop(0)
    while s_lines and not s_lines[-1]:
        s_lines.pop()
    if not s_lines:
        return None
    k = len(s_lines)
    hits = [i for i in range(len(t_lines) - k + 1) if [x.strip() for x in t_lines[i : i + k]] == s_lines]
    if len(hits) != 1:
        return None
    i = hits[0]
    return "\n".join(t_lines[:i] + b.replace.split("\n") + t_lines[i + k :])


def _apply_one(text: str, b: EditBlock, idx: int) -> str:
    if not b.search.strip():
        raise PatchError(f"block {idx}: empty SEARCH (reply with the complete file to add code)")
    n = text.count(b.search)
    if n == 1:
        return text.replace(b.search, b.replace, 1)
    if n > 1:
        raise PatchError(f"block {idx}: SEARCH text matches {n} places; include more surrounding lines")
    out = _fuzzy(text, b)
    if out is None:
        raise PatchError(f"block {idx}: SEARCH text not found in the current file")
    return out


def apply_edit_blocks(files: dict[str, str], blocks: list[EditBlock], default_file: str) -> dict[str, str]:
    out = dict(files)
    for i, b in enumerate(blocks, 1):
        path = b.file or default_file
        if path not in out:
            raise PatchError(f"block {i}: unknown file {path!r}")
        out[path] = _apply_one(out[path], b, i)
    return out


def unified_diff(old: str, new: str, name: str = "design") -> str:
    return "\n".join(
        difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{name}", f"b/{name}", lineterm="")
    )