"""Domain-agnostic prompt assembly for repair and optimization. Domains supply the content."""

from __future__ import annotations

from collections.abc import Sequence

from ..llm.base import ChatMessage
from ..spec.base import SpecBase
from .plugin import HardwareDomainPlugin
from .types import Attempt, DesignSource, Severity, VerificationReport

PATCH_FORMAT = """\
OUTPUT FORMAT: reply with one or more SEARCH/REPLACE edit blocks and nothing else:

<<<<<<< SEARCH
exact lines copied from the current file
=======
replacement lines
>>>>>>> REPLACE

Rules: SEARCH text must match the current file exactly (copy it); keep each block small but
unique in the file; use several blocks for several edits; never repeat unchanged code;
no commentary outside the blocks."""


def full_format(plugin: HardwareDomainPlugin, spec: SpecBase) -> str:
    lang = plugin.code_langs[0] if plugin.code_langs else ""
    return (
        f"OUTPUT FORMAT: reply with the COMPLETE corrected file ({plugin.primary_filename(spec)}) "
        f"in a single ```{lang} fenced block and nothing else."
    )


def render_design(plugin: HardwareDomainPlugin, design: DesignSource) -> str:
    lang = plugin.code_langs[0] if plugin.code_langs else ""
    return "\n\n".join(
        f"FILE: {p}\n```{lang}\n{design.files[p].rstrip()}\n```" for p in sorted(design.files)
    )


def render_failure(report: VerificationReport, limit: int = 8) -> str:
    f = report.failing
    if f is None:
        return "(no failure)"
    passed = [g.gate for g in report.gates if g.passed and not g.skipped]
    lines = [f"Gate '{f.gate}' FAILED ({f.failed_items} issue(s)). Gates passed before it: {passed or 'none'}."]
    for d in f.errors[:limit]:
        lines.append("- " + d.render()[:1100])
    if len(f.errors) > limit:
        lines.append(f"... and {len(f.errors) - limit} more")
    warns = [d for d in f.diagnostics if d.severity == Severity.WARNING][:3]
    for d in warns:
        lines.append("- " + d.render()[:300])
    return "\n".join(lines)


def _hist(history: Sequence[Attempt]) -> str:
    if not history:
        return ""
    body = "\n".join(f"- iteration {a.iteration}: {a.outcome} - {a.summary}" for a in history)
    return f"EARLIER ATTEMPTS (do not repeat these mistakes):\n{body}\n\n"


def _sys(plugin: HardwareDomainPlugin, spec: SpecBase) -> ChatMessage:
    return ChatMessage(role="system", content=plugin.system_prompt(spec))


def design_messages(plugin: HardwareDomainPlugin, spec: SpecBase) -> list[ChatMessage]:
    return [
        _sys(plugin, spec),
        ChatMessage(role="user", content=f"{plugin.render_spec(spec)}\n\n{plugin.design_request(spec)}"),
    ]


def repair_messages(
    plugin: HardwareDomainPlugin,
    spec: SpecBase,
    design: DesignSource,
    report: VerificationReport,
    history: Sequence[Attempt],
    *,
    patch: bool,
) -> list[ChatMessage]:
    body = (
        f"{plugin.render_spec(spec)}\n\nCURRENT DESIGN\n{render_design(plugin, design)}\n\n"
        f"VERIFICATION RESULT\n{render_failure(report)}\n\n{_hist(history)}"
        "TASK: fix the design so it satisfies the specification. Keep the interface exactly as "
        "specified. Fix the underlying logic; never special-case the failing values.\n\n"
        f"{PATCH_FORMAT if patch else full_format(plugin, spec)}"
    )
    return [_sys(plugin, spec), ChatMessage(role="user", content=body)]


def optimize_messages(
    plugin: HardwareDomainPlugin,
    spec: SpecBase,
    design: DesignSource,
    report: VerificationReport,
    objectives: str,
    history: Sequence[Attempt],
    *,
    patch: bool,
) -> list[ChatMessage]:
    metrics = ", ".join(f"{k}={v:g}" for k, v in sorted(report.metrics.items()))
    body = (
        f"{plugin.render_spec(spec)}\n\nCURRENT DESIGN (fully verified correct)\n{render_design(plugin, design)}\n\n"
        f"MEASURED METRICS: {metrics}\nOPTIMIZATION OBJECTIVES:\n{objectives}\n\n{_hist(history)}"
        "TASK: improve the objectives WITHOUT changing behavior or the interface. Any change that "
        "breaks correctness is rejected and discarded. Make one focused improvement at a time.\n\n"
        f"{PATCH_FORMAT if patch else full_format(plugin, spec)}"
    )
    return [_sys(plugin, spec), ChatMessage(role="user", content=body)]


def full_retry_messages(
    plugin: HardwareDomainPlugin,
    spec: SpecBase,
    messages: Sequence[ChatMessage],
    bad_reply: str,
    error: str,
) -> list[ChatMessage]:
    return [
        *messages,
        ChatMessage(role="assistant", content=bad_reply),
        ChatMessage(
            role="user",
            content=f"Your edit could not be applied ({error}).\n{full_format(plugin, spec)}",
        ),
    ]


def format_retry_text(error: str, plugin: HardwareDomainPlugin, spec: SpecBase, patch: bool) -> str:
    fmt = PATCH_FORMAT if patch else full_format(plugin, spec)
    return f"Your reply could not be used: {error}\n{fmt}"