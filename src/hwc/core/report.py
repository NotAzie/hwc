from __future__ import annotations

import json
from pathlib import Path

from ..spec.base import SpecBase
from .types import RunResult, VerificationReport


def confidence_statement(claims: list[str], caveats: list[str]) -> str:
    parts = [*dict.fromkeys(claims), *dict.fromkeys(caveats)]
    return ("; ".join(parts) + ".") if parts else "No verification evidence."


def write_reports(run_dir: Path, spec: SpecBase, result: RunResult, report: VerificationReport | None) -> None:
    data = result.model_dump(mode="json")
    data["gates"] = [g.model_dump(mode="json") for g in report.gates] if report else []
    (run_dir / "report.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    md = [
        f"# hwc run `{result.run_id}`: {spec.name} ({spec.domain})",
        "",
        f"- **Status:** {result.status.value} (stop: {result.stop_reason.value})",
        f"- **Spec digest:** `{result.spec_digest[:16]}`   **Design digest:** `{(result.design_digest or '-')[:16]}`",
        f"- **Iterations:** {result.iterations}   **LLM calls:** {result.llm_calls}   "
        f"**Tokens:** {result.tokens:,}   **Elapsed:** {result.elapsed_s:.1f}s",
    ]
    if result.message:
        md.append(f"- **Message:** {result.message}")
    if result.metrics:
        md += ["", "## Metrics", "", "| metric | final | baseline |", "|---|---|---|"]
        for k, v in sorted(result.metrics.items()):
            b = result.baseline_metrics.get(k)
            md.append(f"| {k} | {v:g} | {'-' if b is None else f'{b:g}'} |")
        if result.score is not None:
            md.append(f"\nScore vs baseline (lower is better): {result.score:.3f}")
    md += ["", "## Confidence", "", result.confidence or "n/a"]
    if report:
        md += ["", "## Gates", ""]
        for g in report.gates:
            state = "pass" if g.passed and not g.skipped else ("skipped" if g.skipped else "FAIL")
            md.append(f"- `{g.gate}`: {state} ({g.duration_s:.2f}s)")
    if result.artifacts:
        md += ["", "## Artifacts", ""]
        md += [f"- `{a.path}` ({a.kind}): {a.description}" for a in result.artifacts]
    (run_dir / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")