"""Reference/test domain: the 'hardware' is a pure-Python function. Exercises the full plugin
contract and the whole engine with ZERO external tools (and is the CI-safe fallback backend)."""

from __future__ import annotations

import ast
import random
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from ...core.oracle_loop import build_validated
from ...core.plugin import Gate, GateContext, HardwareDomainPlugin, Oracle, OracleContext
from ...core.sandbox import run_python_sandboxed
from ...core.toolchain import ToolRunner, ToolStatus
from ...core.types import DesignSource, Diagnostic, ExportedArtifact, GateResult, Phase, VerificationReport
from ...core.util import rand_value, sha256_text
from ...errors import FormatError, OracleError
from ...llm.base import ChatMessage
from ...llm.extract import extract_code
from ...spec.base import SpecBase, StrictModel

_FN_DRIVER = '''
fn = ns.get(payload["entry"])
if fn is None:
    raise ValueError("source must define a function named %s" % payload["entry"])
result = []
for v in payload["vectors"]:
    o = fn(dict(v))
    if not isinstance(o, dict):
        raise ValueError("function must return a dict of outputs")
    result.append({k: int(o[k]) & m for k, m in payload["masks"].items()})
'''


class ToyCase(StrictModel):
    inputs: dict[str, int]
    expect: dict[str, int] = Field(default_factory=dict)


class ToySpec(SpecBase):
    domain: Literal["toy"] = "toy"
    inputs: dict[str, int] = Field(min_length=1)  # name -> width
    outputs: dict[str, int] = Field(min_length=1)
    rules: list[str] = Field(min_length=1)
    directed: list[ToyCase] = Field(default_factory=list)
    random_vectors: int = Field(200, ge=0, le=1_000_000)
    acceptance_vectors: int = Field(1000, ge=1, le=5_000_000)

    @field_validator("inputs", "outputs")
    @classmethod
    def _widths(cls, v: dict[str, int]) -> dict[str, int]:
        for name, width in v.items():
            if not isinstance(width, int) or not 1 <= width <= 1024:
                raise ValueError(f"width of '{name}' must be an integer in 1..1024, got {width!r}")
        return v

    @model_validator(mode="after")
    def _check(self) -> "ToySpec":
        if not any(c.expect for c in self.directed) and self.random_vectors < 1:
            raise ValueError(
                "verification needs at least one directed `expect` or random_vectors >= 1; "
                "otherwise the feedback phase has no checked vectors"
            )
        for i, c in enumerate(self.directed):
            if set(c.inputs) != set(self.inputs):
                raise ValueError(f"directed[{i}] must set exactly the inputs {sorted(self.inputs)}")
            for k, v in c.inputs.items():
                if not 0 <= v < (1 << self.inputs[k]):
                    raise ValueError(f"directed[{i}]: {k}={v} does not fit {self.inputs[k]} bits")
            for k, v in c.expect.items():
                if k not in self.outputs or not 0 <= v < (1 << self.outputs[k]):
                    raise ValueError(f"directed[{i}]: bad expect {k}={v}")
        return self


def _eval(source: str, entry: str, spec: ToySpec, vectors: list[dict[str, int]]) -> list[dict[str, int]]:
    payload = {"entry": entry, "vectors": vectors, "masks": {k: (1 << w) - 1 for k, w in spec.outputs.items()}}
    res = run_python_sandboxed(source, _FN_DRIVER, payload, timeout_s=30)
    if not res.ok:
        raise OracleError(res.error) if entry == "golden" else RuntimeError(res.error)
    return res.value


class ToyOracle(Oracle):
    def __init__(self, spec: ToySpec, source: str, validated: int) -> None:
        self.spec, self.source, self.validated = spec, source, validated

    def vectors(self, seed: int, n: int) -> list[dict[str, int]]:
        rng = random.Random(seed)
        vs = [dict(c.inputs) for c in self.spec.directed]
        vs += [{k: rand_value(rng, w) for k, w in self.spec.inputs.items()} for _ in range(n)]
        return vs

    def expected(self, vectors: list[dict[str, int]]) -> list[dict[str, int]]:
        return _eval(self.source, "golden", self.spec, vectors)

    def fingerprint(self) -> str:
        return sha256_text(self.source)

    def describe(self) -> dict[str, Any]:
        return {"kind": "python-golden-function", "validated_expected_values": self.validated}

    def assurance(self) -> tuple[list[str], list[str]]:
        claims = [f"golden agrees with {self.validated} author-provided values"] if self.validated else []
        return claims, ["golden model is LLM-authored from the spec"]


class ToyParseGate(Gate):
    name = "parse"

    def run(self, ctx: GateContext) -> GateResult:
        src = ctx.design.primary_text
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            return GateResult.fail("parse", [Diagnostic(gate="parse", code="syntax", message=str(e), location=f"line {e.lineno}")])
        if not any(isinstance(n, ast.FunctionDef) and n.name == "design" for n in tree.body):
            return GateResult.fail("parse", [Diagnostic(gate="parse", code="no_design", message="define a top-level `def design(inputs)`")])
        return GateResult.ok("parse", metrics={"ast_nodes": float(sum(1 for _ in ast.walk(tree)))}, claims=["parses; defines design()"])


class ToyTestGate(Gate):
    name = "tests"

    def run(self, ctx: GateContext) -> GateResult:
        spec: ToySpec = ctx.spec  # type: ignore[assignment]
        oracle: ToyOracle = ctx.oracle  # type: ignore[assignment]
        n = spec.acceptance_vectors if ctx.phase == Phase.ACCEPTANCE else spec.random_vectors
        vecs = oracle.vectors(ctx.seed, n)
        if not vecs:
            return GateResult.fail("tests", [Diagnostic(gate="tests", code="no_vectors",
                                                        message="verification produced no test vectors; add directed cases or random_vectors")])
        want = oracle.expected(vecs)
        try:
            got = _eval(ctx.design.primary_text, "design", spec, vecs)
        except RuntimeError as e:
            return GateResult.fail("tests", [Diagnostic(gate="tests", code="runtime_error", message=str(e))])
        bad = [(v, g, w) for v, g, w in zip(vecs, got, want) if g != w]
        if bad:
            diags = [Diagnostic(gate="tests", code="mismatch_summary", message=f"{len(bad)} of {len(vecs)} vectors mismatched (first 5 shown)")]
            for v, g, w in bad[:5]:
                diags.append(Diagnostic(gate="tests", code="mismatch", message=f"inputs {v}: got {g}, expected {w}"))
            return GateResult.fail("tests", diags, failed_items=len(bad))
        nd = len(spec.directed)
        return GateResult.ok("tests", claims=[f"{nd} directed + {len(vecs) - nd:,} randomized vectors matched the golden model"])


class ToyPlugin(HardwareDomainPlugin):
    name = "toy"
    title = "Toy domain (pure-Python function as hardware): reference + zero-install backend"
    spec_model = ToySpec
    metrics = frozenset({"ast_nodes"})
    code_langs = ("python", "py")

    def spec_authoring_guide(self) -> str:
        return "Produce a YAML spec with keys: name, domain: toy, inputs{name:width}, outputs{name:width}, rules[], directed[]."

    def system_prompt(self, spec: SpecBase) -> str:
        return ("You write a small pure-Python function `def design(inputs)` taking a dict of input ints and returning a dict of "
                "output ints. Plain Python only (no imports except math). Implement the general behavior, never special-case values.")

    def render_spec(self, spec: SpecBase) -> str:
        assert isinstance(spec, ToySpec)
        rules = "\n".join(f"  {i}. {r}" for i, r in enumerate(spec.rules, 1))
        return (f"SPECIFICATION `{spec.name}`: {spec.description}\nInputs (name:width): {spec.inputs}\n"
                f"Outputs (name:width, truncated to width): {spec.outputs}\nRules:\n{rules}")

    def primary_filename(self, spec: SpecBase) -> str:
        return "design.py"

    def extract_design(self, text: str, spec: SpecBase, base: DesignSource | None = None) -> DesignSource:
        code = extract_code(text, self.code_langs, re.compile(r"def\s+design\s*\("))
        return DesignSource(files={"design.py": code.rstrip() + "\n"}, primary="design.py")

    def build_oracle(self, spec: SpecBase, ctx: OracleContext) -> Oracle:
        assert isinstance(spec, ToySpec)
        sys_p = ("You write a pure-Python reference function `def golden(inputs)` (dict of ints in, dict of ints out) "
                 "from a specification. You have never seen an implementation. One ```python block only.")
        msgs = [ChatMessage(role="system", content=sys_p),
                ChatMessage(role="user", content=self.render_spec(spec) + "\n\nWrite golden() now.")]
        dvecs = [dict(c.inputs) for c in spec.directed]

        def validate(src: str) -> list[str]:
            try:
                got = _eval(src, "golden", spec, dvecs or [{k: 0 for k in spec.inputs}])
            except OracleError as e:
                return [f"crashed: {e}"]
            return [f"inputs {c.inputs}: {k} must be {v} but you returned {got[i][k]}"
                    for i, c in enumerate(spec.directed) for k, v in c.expect.items() if got[i][k] != v]

        src = build_validated(ctx, msgs, extract=lambda t: extract_code(t, self.code_langs, re.compile(r"def\s+golden\s*\(")),
                              validate=validate, purpose="golden")
        (ctx.workdir / "golden.py").write_text(src + "\n", encoding="utf-8")
        return ToyOracle(spec, src, sum(len(c.expect) for c in spec.directed))

    def gates(self, spec: SpecBase) -> list[Gate]:
        return [ToyParseGate(), ToyTestGate()]

    def export(self, spec, design, report: VerificationReport, outdir: Path, oracle, runner: ToolRunner) -> list[ExportedArtifact]:  # type: ignore[no-untyped-def]
        (outdir / "design.py").write_text(design.primary_text, encoding="utf-8")
        (outdir / "golden.py").write_text(oracle.source + "\n", encoding="utf-8")
        return [ExportedArtifact(path="design.py", kind="python", description="Verified design"),
                ExportedArtifact(path="golden.py", kind="golden-model", description="Reference model")]

    def doctor(self, runner: ToolRunner) -> list[ToolStatus]:
        return []