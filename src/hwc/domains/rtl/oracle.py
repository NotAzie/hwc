"""Isolated oracle: LLM-authored Python golden model built from the spec ALONE."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ...core.oracle_loop import build_validated
from ...core.plugin import Oracle, OracleContext
from ...core.sandbox import run_python_sandboxed
from ...core.util import sha256_text
from ...errors import OracleError
from ...llm.base import ChatMessage
from ...llm.extract import extract_code
from .prompts import golden_system, golden_user
from .spec import RTLSpec
from .stimulus import Cycle, Segment, assemble, directed_segments, random_segments

_MODEL_DRIVER = '''
Model = ns.get("Model")
if Model is None:
    raise ValueError("source must define class Model")
outs = payload["outputs"]
masks = payload["masks"]
result = []
for seg in payload["segments"]:
    m = Model(dict(payload["params"]))
    if hasattr(m, "reset"):
        m.reset()
    rows = []
    for inp in seg:
        o = m.step(dict(inp))
        if not isinstance(o, dict):
            raise ValueError("step() must return a dict of output values")
        row = {}
        for name in outs:
            if name not in o:
                raise ValueError("step() result is missing output '%s'" % name)
            v = o[name]
            row[name] = None if v is None else (int(v) & masks[name])
        rows.append(row)
    result.append(rows)
'''


class GoldenError(OracleError):
    pass


class GoldenRunner:
    def __init__(self, spec: RTLSpec, source: str) -> None:
        self.spec, self.source = spec, source

    def evaluate(self, segments: list[Segment]) -> list[list[dict[str, int | None]]]:
        payload = {
            "params": self.spec.interface.parameters,
            "outputs": [o.name for o in self.spec.outputs],
            "masks": {o.name: (1 << o.width) - 1 for o in self.spec.outputs},
            "segments": [s.steps for s in segments],
        }
        res = run_python_sandboxed(self.source, _MODEL_DRIVER, payload, timeout_s=90)
        if not res.ok:
            raise GoldenError(res.error)
        return res.value


class RTLOracle(Oracle):
    def __init__(self, spec: RTLSpec, source: str, validated_values: int) -> None:
        self.spec, self.source, self.validated_values = spec, source, validated_values
        self._runner = GoldenRunner(spec, source)
        self._cache: dict[tuple[int, int], list[Cycle]] = {}

    def cycles(self, seed: int, n_random: int) -> list[Cycle]:
        key = (seed, n_random)
        if key not in self._cache:
            segs = directed_segments(self.spec) + random_segments(self.spec, seed, n_random)
            self._cache[key] = assemble(self.spec, segs, self._runner.evaluate(segs))
        return self._cache[key]

    def fingerprint(self) -> str:
        return sha256_text(self.source)

    def describe(self) -> dict[str, Any]:
        return {"kind": "python-golden-model", "validated_expected_values": self.validated_values, "source_sha256": self.fingerprint()}

    def assurance(self) -> tuple[list[str], list[str]]:
        if self.validated_values:
            claims = [f"golden model agrees with {self.validated_values} author-provided expected values"]
            caveats: list[str] = []
        else:
            claims = []
            caveats = ["golden model was NOT cross-checked against any author-provided expected values"]
        caveats.append("golden model is LLM-authored from the spec")
        return claims, caveats


def build_rtl_oracle(spec: RTLSpec, ctx: OracleContext) -> RTLOracle:
    dsegs = directed_segments(spec)
    smoke = random_segments(spec, seed=7, n=64)
    n_expected = sum(len(s.expect) for t in spec.verification.directed for s in t.steps)

    def validate(src: str) -> list[str]:
        try:
            outs = GoldenRunner(spec, src).evaluate(dsegs + smoke)
        except GoldenError as e:
            return [f"your model crashed or was rejected: {e}"]
        problems: list[str] = []
        for t, seg, rows in zip(spec.verification.directed, dsegs, outs):
            for i, st in enumerate(t.steps):
                for k, want in st.expect.items():
                    got = rows[i][k]
                    if got != want:
                        problems.append(
                            f"test '{t.name}' step {i}: output '{k}' must be {want} (given by the spec author) "
                            f"but your model returned {got}; inputs were {seg.steps[i]}"
                        )
        return problems

    src = build_validated(
        ctx,
        [ChatMessage(role="system", content=golden_system(spec)), ChatMessage(role="user", content=golden_user(spec))],
        extract=lambda t: extract_code(t, ("python", "py"), re.compile(r"class\s+Model\b")),
        validate=validate,
        purpose="golden",
    )
    (Path(ctx.workdir) / "golden_model.py").write_text(src + "\n", encoding="utf-8")
    return RTLOracle(spec, src, n_expected)