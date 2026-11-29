"""Minimal S-expression reader for KiCad files and netlists (no external deps).

Only the subset needed to read boards, netlists and reports. It is deliberately
permissive: KiCad's format changes between releases and unknown nodes are kept.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

_TOKEN = re.compile(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()]+')


def parse_sexpr(text: str) -> list[Any]:
    """Parse into nested lists of strings. Raises ValueError on unbalanced input."""
    stack: list[list[Any]] = [[]]
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if tok == "(":
            stack.append([])
        elif tok == ")":
            if len(stack) < 2:
                raise ValueError("unbalanced ')' in S-expression")
            node = stack.pop()
            stack[-1].append(node)
        else:
            if tok.startswith('"'):
                tok = tok[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            stack[-1].append(tok)
    if len(stack) != 1:
        raise ValueError("unbalanced '(' in S-expression (truncated file?)")
    return stack[0]


def tag(node: Any) -> str | None:
    if isinstance(node, list) and node and isinstance(node[0], str):
        return node[0]
    return None


def walk(nodes: Any, want: str) -> Iterator[list[Any]]:
    """Yield every list whose head is `want`, depth-first."""
    if not isinstance(nodes, list):
        return
    for n in nodes:
        if isinstance(n, list):
            if tag(n) == want:
                yield n
            yield from walk(n, want)


def child(node: list[Any], want: str) -> list[Any] | None:
    for c in node[1:]:
        if isinstance(c, list) and tag(c) == want:
            return c
    return None


def children(node: list[Any], want: str) -> list[list[Any]]:
    return [c for c in node[1:] if isinstance(c, list) and tag(c) == want]


def as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
