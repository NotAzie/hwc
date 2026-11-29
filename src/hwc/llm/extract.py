"""Strict extraction of code from model replies (robust to 7B-14B model habits)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..errors import FormatError

_FENCE = re.compile(r"```([A-Za-z0-9_+\-]*)[ \t]*\n(.*?)```", re.S)


def strip_reasoning(text: str) -> str:
    """Drop <think>...</think> preambles emitted by reasoning models."""
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    return text


def extract_code(text: str, langs: Sequence[str], must_match: re.Pattern[str] | None = None) -> str:
    clean = strip_reasoning(text)
    want = {x.lower() for x in langs}
    blocks = [(lang.lower(), body) for lang, body in _FENCE.findall(clean)]
    for group in ([b for lang, b in blocks if lang in want], [b for lang, b in blocks if lang not in want]):
        cands = [b for b in group if must_match is None or must_match.search(b)]
        if cands:
            return max(cands, key=len).strip("\n")
    if not blocks and (must_match is None or must_match.search(clean)):
        return clean.strip()
    if clean.count("```") % 2 == 1:
        raise FormatError("reply looks truncated (unclosed code fence); reply with the complete file")
    raise FormatError(
        "no code block with the required content was found; reply with one fenced code block "
        f"({'/'.join(langs) or 'code'}) containing the complete file"
    )