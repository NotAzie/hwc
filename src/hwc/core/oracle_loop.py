"""Generic 'ask LLM -> extract -> validate -> feed problems back' loop for building oracles."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from ..errors import FormatError, OracleError
from ..llm.base import ChatMessage
from .plugin import OracleContext


def build_validated(
    ctx: OracleContext,
    messages: Sequence[ChatMessage],
    *,
    extract: Callable[[str], str],
    validate: Callable[[str], list[str]],
    purpose: str,
) -> str:
    msgs = list(messages)
    problems: list[str] = []
    for attempt in range(ctx.max_repairs + 1):
        text = ctx.ask(msgs, f"{purpose}#{attempt}")
        try:
            src = extract(text)
        except FormatError as e:
            problems = [f"format: {e}"]
        else:
            problems = validate(src)
            if not problems:
                return src
        shown = "\n".join(f"- {p}" for p in problems[:6])
        msgs = [
            *msgs,
            ChatMessage(role="assistant", content=text),
            ChatMessage(
                role="user",
                content=f"Your reference model was rejected:\n{shown}\n\n"
                "Fix it and reply with the complete corrected code block only.",
            ),
        ]
    raise OracleError(
        f"could not obtain a validated reference model after {ctx.max_repairs + 1} attempts: "
        + "; ".join(problems[:3])
    )