"""The engine. SACRED invariants (see HANDOFF.md):
  I1. Optimization only begins after a design passes ALL gates AND hidden-seed acceptance.
  I2. Every optimization candidate must re-pass ALL gates + acceptance; `best` only ever moves
      to a fully verified, strictly better design (ratchet). Correctness is never traded for score.
  I3. The oracle is built from the spec alone; the design LLM never sees oracle internals.
  I4. Every LLM call, candidate, verification and decision is appended to the hash-chained ledger.
"""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import HWCConfig
from ..errors import (
    BudgetExhausted,
    EnvironmentProblem,
    FormatError,
    LLMError,
    OracleError,
    PatchError,
    SpecError,
    ToolMissingError,
)
from ..llm.base import ChatMessage, LLMClient, Usage, estimate_tokens
from ..spec.base import Objective, SpecBase
from . import prompts
from .budget import Budget
from .ledger import Ledger
from .patching import apply_edit_blocks, parse_edit_blocks, unified_diff
from .plugin import GateContext, HardwareDomainPlugin, Oracle, OracleContext
from .report import confidence_statement, write_reports
from .toolchain import SubprocessRunner, ToolRunner
from .types import (
    Attempt,
    DesignSource,
    Diagnostic,
    ExportedArtifact,
    GateResult,
    Phase,
    RunResult,
    RunStatus,
    Severity,
    StopReason,
    VerificationReport,
)
from .util import sha256_text


@dataclass
class _State:
    status: RunStatus = RunStatus.ABORTED
    stop: StopReason = StopReason.INTERNAL
    message: str = ""
    oracle: Oracle | None = None
    design: DesignSource | None = None
    report: VerificationReport | None = None
    last_candidate: DesignSource | None = None
    last_report: VerificationReport | None = None
    baseline: dict[str, float] = field(default_factory=dict)
    score: float | None = None
    iterations: int = 0
    artifacts: list[ExportedArtifact] = field(default_factory=list)
    extra_caveats: list[str] = field(default_factory=list)

    def abort(self, stop: StopReason, msg: str) -> None:
        self.status, self.stop, self.message = RunStatus.ABORTED, stop, msg

    def fail(self, stop: StopReason, msg: str) -> None:
        self.status, self.stop, self.message = RunStatus.FAILED, stop, msg


class Engine:
    def __init__(
        self,
        plugin: HardwareDomainPlugin,
        llm: LLMClient,
        config: HWCConfig,
        run_dir: Path,
        *,
        oracle_llm: LLMClient | None = None,
        runner: ToolRunner | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self.plugin = plugin
        self.llm = llm
        self.oracle_llm = oracle_llm or llm
        self.cfg = config
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = self.run_dir.name
        self.runner = runner or SubprocessRunner()
        self.ledger = Ledger(self.run_dir, self.run_id)
        self.budget = Budget(config.budget.max_iterations, config.budget.token_cap, config.budget.wall_clock_s)
        self.progress = progress or (lambda msg: None)
        self._salt = secrets.token_hex(8)  # hidden-acceptance salt; recorded in the ledger, never prompted

    # ================================================================================ public
    def run(self, spec: SpecBase) -> RunResult:
        self._record_start(spec)
        st = _State()
        try:
            self._run_inner(spec, st)
        except SpecError as e:
            st.abort(StopReason.SPEC_INVALID, str(e))
        except ToolMissingError as e:
            st.abort(StopReason.ENVIRONMENT, f"{e}. Run `hwc doctor`.")
        except EnvironmentProblem as e:
            st.abort(StopReason.ENVIRONMENT, str(e))
        except OracleError as e:
            st.abort(StopReason.ORACLE_FAILED, str(e))
        except LLMError as e:
            st.abort(StopReason.LLM_ERROR, str(e))
        except BudgetExhausted as e:
            st.fail(StopReason(e.reason), str(e))
        except Exception as e:  # noqa: BLE001
            self.ledger.append("run_end", {"status": "crashed", "error": repr(e), "trace": traceback.format_exc()})
            raise
        return self._finish(spec, st)

    # ================================================================================ phases
    def _run_inner(self, spec: SpecBase, st: _State) -> None:
        errs = [d for d in self.plugin.validate_spec(spec) if d.severity == Severity.ERROR]
        if errs:
            raise SpecError("; ".join(d.message for d in errs))
        st.oracle = self._build_oracle(spec)
        out = self._correctness_phase(spec, st)
        if out is None:
            return
        st.design, st.report = out
        st.baseline = dict(st.report.metrics)
        self._optimize(spec, st)
        st.status = RunStatus.VERIFIED
        st.artifacts = self._export(spec, st)

    def _build_oracle(self, spec: SpecBase) -> Oracle:
        octx = OracleContext(
            ask=lambda msgs, purpose: self._ask(msgs, f"oracle:{purpose}", llm=self.oracle_llm),
            workdir=self.run_dir / "oracle",
            max_repairs=self.cfg.loop.oracle_max_repairs,
            record=lambda t, d: self.ledger.append(t, d),
        )
        octx.workdir.mkdir(parents=True, exist_ok=True)
        self.progress("[oracle] building golden reference from the spec alone")
        oracle = self.plugin.build_oracle(spec, octx)
        claims, caveats = oracle.assurance()
        self.ledger.append(
            "oracle_built",
            {"fingerprint": oracle.fingerprint(), "claims": claims, "caveats": caveats, "describe": oracle.describe()},
        )
        return oracle

    def _correctness_phase(self, spec: SpecBase, st: _State) -> tuple[DesignSource, VerificationReport] | None:
        bc = self.cfg.budget
        w = self.cfg.loop.history_window
        current: DesignSource | None = None
        report: VerificationReport | None = None
        history: list[Attempt] = []
        best_key: tuple[int, int] | None = None
        stagnant = 0
        for it in range(1, bc.max_iterations + 1):
            self.budget.check()
            st.iterations = it
            label = f"c{it:02d}"
            self.progress(f"[{label}] {'drafting design' if current is None else 'repairing design'}")
            try:
                if current is None or report is None:
                    cand = self._generate(
                        spec, prompts.design_messages(self.plugin, spec), base=None, label=label, purpose=f"design:{label}"
                    )
                else:
                    msgs = prompts.repair_messages(
                        self.plugin, spec, current, report, history[-w:] if w else [], patch=self.cfg.loop.patch_mode
                    )
                    cand = self._generate(spec, msgs, base=current, label=label, purpose=f"repair:{label}")
            except FormatError as e:
                history.append(Attempt(iteration=it, outcome="format_error", summary=str(e)[:200]))
                stagnant += 1
                if stagnant >= bc.plateau_patience:
                    st.fail(StopReason.FORMAT_ERROR, f"model repeatedly produced unusable output: {e}")
                    return None
                continue
            if current is not None and cand.digest() == current.digest():
                history.append(Attempt(iteration=it, outcome="unchanged", summary="your reply did not change the design"))
            st.last_candidate = current = cand
            report = self._verify(spec, st.oracle, cand, label, Phase.FEEDBACK, spec.seed + it, it)  # type: ignore[arg-type]
            st.last_report = report
            if report.passed:
                acc = self._verify(
                    spec, st.oracle, cand, f"{label}-acc", Phase.ACCEPTANCE, self._acceptance_seed(label), it  # type: ignore[arg-type]
                )
                st.last_report = acc
                self.ledger.append("decision", {"phase": "correctness", "label": label, "candidate": cand.digest(),
                                                "accepted": acc.passed, "reason": "acceptance " + ("passed" if acc.passed else "failed")})
                if acc.passed:
                    return cand, acc
                report = acc
            history.append(Attempt(iteration=it, outcome="failed", summary=self._summarize_failure(report)))
            key = report.progress_key()
            if best_key is None or key > best_key:
                best_key, stagnant = key, 0
            else:
                stagnant += 1
            if stagnant >= bc.plateau_patience:
                st.fail(StopReason.PLATEAU, f"no progress for {stagnant} iterations; last: {self._summarize_failure(report)}")
                return None
        st.fail(
            StopReason.MAX_ITERATIONS,
            f"design not verified after {bc.max_iterations} iterations"
            + (f"; last: {self._summarize_failure(report)}" if report else ""),
        )
        return None

    def _optimize(self, spec: SpecBase, st: _State) -> None:
        assert st.design is not None and st.report is not None and st.oracle is not None
        opt = spec.optimization
        objs = opt.objectives
        st.stop = StopReason.NO_OBJECTIVES
        if not objs or opt.max_iterations == 0:
            return
        missing = [o.metric for o in objs if o.metric not in st.report.metrics]
        if missing:
            st.extra_caveats.append(f"optimization skipped: verification did not produce metrics {missing}")
            return
        best, best_report = st.design, st.report
        best_score = self._score(objs, best_report.metrics, st.baseline)
        st.score = best_score
        if opt.stop_when_targets_met and self._targets_met(objs, best_report.metrics):
            st.stop = StopReason.TARGETS_MET
            return
        w = self.cfg.loop.history_window
        history: list[Attempt] = []
        stagnant = 0
        st.stop = StopReason.OPT_MAX_ITERATIONS
        try:
            for k in range(1, opt.max_iterations + 1):
                self.budget.check()
                label = f"o{k:02d}"
                self.progress(f"[{label}] optimizing (score {best_score:.3f})")
                try:
                    msgs = prompts.optimize_messages(
                        self.plugin, spec, best, best_report,
                        self._objective_text(objs, best_report.metrics, st.baseline),
                        history[-w:] if w else [], patch=self.cfg.loop.patch_mode,
                    )
                    cand = self._generate(spec, msgs, base=best, label=label, purpose=f"optimize:{label}")
                except FormatError as e:
                    history.append(Attempt(iteration=k, outcome="format_error", summary=str(e)[:200]))
                    stagnant += 1
                    if stagnant >= opt.patience:
                        st.stop = StopReason.PLATEAU
                        break
                    continue
                rep = self._verify(spec, st.oracle, cand, label, Phase.FEEDBACK, spec.seed + 1000 + k, k)
                if rep.passed:
                    rep = self._verify(spec, st.oracle, cand, f"{label}-acc", Phase.ACCEPTANCE, self._acceptance_seed(label), k)
                accepted, reason, score = False, "", None
                if not rep.passed:
                    reason = f"failed gate '{rep.failing.gate if rep.failing else '?'}'"
                else:
                    score = self._score(objs, rep.metrics, st.baseline)
                    if score < best_score * (1 - opt.min_relative_improvement):
                        accepted, reason = True, "improved score"
                    else:
                        reason = "no sufficient improvement"
                delta = {m: round(v - best_report.metrics[m], 6) for m, v in rep.metrics.items() if m in best_report.metrics}
                self.ledger.append(
                    "decision",
                    {"phase": "optimize", "label": label, "candidate": cand.digest(), "accepted": accepted, "reason": reason,
                     "metrics": rep.metrics, "delta_vs_best": delta, "score": score, "best_score": best_score},
                )
                if accepted:
                    best, best_report, best_score, stagnant = cand, rep, float(score), 0  # type: ignore[arg-type]
                    history.append(Attempt(iteration=k, outcome="accepted", summary=f"score {best_score:.3f}, delta {delta}"))
                    if opt.stop_when_targets_met and self._targets_met(objs, best_report.metrics):
                        st.stop = StopReason.TARGETS_MET
                        break
                else:
                    stagnant += 1
                    history.append(Attempt(iteration=k, outcome="rejected", summary=f"{reason}; delta {delta}" if delta else reason))
                    if stagnant >= opt.patience:
                        st.stop = StopReason.PLATEAU
                        break
        except BudgetExhausted as e:
            st.stop = StopReason(e.reason)
        except LLMError as e:
            st.stop = StopReason.LLM_ERROR
            st.extra_caveats.append(f"optimization stopped early: {e}")
        finally:
            st.design, st.report, st.score = best, best_report, best_score

    # ================================================================================ helpers
    def _acceptance_seed(self, label: str) -> int:
        return int(hashlib.sha256(f"{self._salt}:{label}".encode()).hexdigest()[:8], 16)

    def _ask(self, messages: list[ChatMessage] | Any, purpose: str, *, llm: LLMClient | None = None) -> str:
        self.budget.check()
        client = llm or self.llm
        req_blob = self.ledger.put_blob(json.dumps([m.model_dump() for m in messages], ensure_ascii=False, indent=1))
        comp = client.complete(messages)
        usage = comp.usage
        if usage.total == 0:
            usage = Usage(
                prompt_tokens=estimate_tokens("".join(m.content for m in messages)),
                completion_tokens=estimate_tokens(comp.text),
            )
        self.budget.charge(usage)
        self.ledger.append(
            "llm_call",
            {
                "purpose": purpose, "model": client.model_id, "request_blob": req_blob,
                "response_blob": self.ledger.put_blob(comp.text),
                "prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens,
                "tokens_total": self.budget.tokens_used, "latency_s": round(comp.latency_s, 3),
                "finish_reason": comp.finish_reason,
            },
        )
        return comp.text

    def _generate(
        self, spec: SpecBase, messages: list[ChatMessage], *, base: DesignSource | None, label: str, purpose: str
    ) -> DesignSource:
        patch_mode = base is not None and self.cfg.loop.patch_mode
        msgs = list(messages)
        last_err = "no attempt made"
        for attempt in range(self.cfg.loop.format_retries + 1):
            text = self._ask(msgs, f"{purpose}:{attempt}")
            mode = "patch" if patch_mode else ("initial" if base is None else "full")
            try:
                design = self._apply_patch(spec, base, text) if patch_mode and base else self.plugin.extract_design(text, spec, base)
                self._record_candidate(label, design, base, mode)
                return design
            except PatchError as e:
                last_err = str(e)
                self.ledger.append("patch_failed", {"label": label, "error": last_err, "reply_blob": self.ledger.put_blob(text)})
                patch_mode = False  # automatic whole-file fallback
                msgs = prompts.full_retry_messages(self.plugin, spec, messages, text, last_err)
            except FormatError as e:
                last_err = str(e)
                self.ledger.append("format_error", {"label": label, "error": last_err, "reply_blob": self.ledger.put_blob(text)})
                msgs = [
                    *msgs,
                    ChatMessage(role="assistant", content=text),
                    ChatMessage(role="user", content=prompts.format_retry_text(last_err, self.plugin, spec, patch_mode)),
                ]
        raise FormatError(f"no usable output after {self.cfg.loop.format_retries + 1} attempts: {last_err}")

    def _apply_patch(self, spec: SpecBase, base: DesignSource, text: str) -> DesignSource:
        blocks = parse_edit_blocks(text)
        if not blocks:  # model ignored the edit format; accept a complete file if that is what it sent
            try:
                return self.plugin.extract_design(text, spec, base)
            except FormatError as e:
                raise PatchError("reply contained neither edit blocks nor a complete file") from e
        files = apply_edit_blocks(base.files, blocks, base.primary)
        return DesignSource(files=files, primary=base.primary)

    def _record_candidate(self, label: str, design: DesignSource, base: DesignSource | None, mode: str) -> None:
        diff = unified_diff(base.primary_text if base else "", design.primary_text, design.primary)
        self.ledger.append(
            "candidate",
            {"label": label, "digest": design.digest(), "parent": base.digest() if base else None, "mode": mode,
             "diff_blob": self.ledger.put_blob(diff), "source_blob": self.ledger.put_blob(design.primary_text)},
        )

    def _verify(
        self, spec: SpecBase, oracle: Oracle, design: DesignSource, label: str, phase: Phase, seed: int, iteration: int
    ) -> VerificationReport:
        workdir = self.run_dir / "iterations" / label
        (workdir / "src").mkdir(parents=True, exist_ok=True)
        for rel, text in design.files.items():
            p = workdir / "src" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        ctx = GateContext(spec=spec, design=design, oracle=oracle, workdir=workdir, runner=self.runner,
                          phase=phase, seed=seed, iteration=iteration)
        results: list[GateResult] = []
        failed: str | None = None
        for gate in self.plugin.gates(spec):
            if failed:
                results.append(GateResult.not_run(gate.name, f"not run: gate '{failed}' failed first"))
                continue
            t0 = time.monotonic()
            try:
                res = gate.run(ctx)
            except (ToolMissingError, EnvironmentProblem):
                raise
            except OracleError:
                raise
            except Exception as e:  # noqa: BLE001 - a crashing gate must not kill the run
                self.ledger.append("verification", {"label": label, "gate_crash": gate.name, "trace": traceback.format_exc()})
                res = GateResult.fail(gate.name, [Diagnostic(gate=gate.name, code="gate_crash", message=f"internal gate error: {e!r}")])
            res.duration_s = round(time.monotonic() - t0, 3)
            results.append(res)
            if not res.passed:
                failed = gate.name
        report = VerificationReport(design_digest=design.digest(), phase=phase, seed=seed, gates=results, workdir=str(workdir))
        self.ledger.append(
            "verification",
            {
                "label": label, "phase": phase.value, "seed": seed, "design": design.digest(), "passed": report.passed,
                "metrics": report.metrics,
                "gates": [
                    {"gate": g.gate, "passed": g.passed, "skipped": g.skipped, "failed_items": g.failed_items,
                     "duration_s": g.duration_s, "first_error": (g.errors[0].message[:300] if g.errors else None)}
                    for g in results
                ],
            },
        )
        self.progress(f"    {label} {phase.value}: " + ("PASS" if report.passed else f"FAIL at '{report.failing.gate if report.failing else '?'}'"))
        return report

    @staticmethod
    def _summarize_failure(report: VerificationReport | None) -> str:
        f = report.failing if report else None
        if not f:
            return "unknown failure"
        first = f.errors[0].message.splitlines()[0][:160] if f.errors else ""
        return f"failed at gate '{f.gate}' ({f.failed_items} issue(s)): {first}"

    @staticmethod
    def _score(objs: list[Objective], metrics: dict[str, float], base: dict[str, float]) -> float:
        """Weighted mean of per-objective ratios vs baseline; baseline == 1.0, lower is better."""
        total = wsum = 0.0
        for o in objs:
            v, b = metrics.get(o.metric), base.get(o.metric)
            if v is None or b is None:
                continue
            ratio = (v + 1.0) / (b + 1.0) if o.direction == "minimize" else (b + 1.0) / (v + 1.0)
            total += o.weight * ratio
            wsum += o.weight
        return total / wsum if wsum else 1.0

    @staticmethod
    def _targets_met(objs: list[Objective], metrics: dict[str, float]) -> bool:
        tgt = [o for o in objs if o.target is not None]
        if not tgt:
            return False
        return all(
            (metrics.get(o.metric, math.inf) <= o.target) if o.direction == "minimize"  # type: ignore[operator]
            else (metrics.get(o.metric, -math.inf) >= o.target)  # type: ignore[operator]
            for o in tgt
        )

    @staticmethod
    def _objective_text(objs: list[Objective], cur: dict[str, float], base: dict[str, float]) -> str:
        lines = []
        for o in objs:
            t = f", target {o.target:g}" if o.target is not None else ""
            lines.append(
                f"- {o.direction} {o.metric} (weight {o.weight:g}): current {cur.get(o.metric, float('nan')):g}, "
                f"baseline {base.get(o.metric, float('nan')):g}{t}"
            )
        return "\n".join(lines)

    # ================================================================================ output
    def _record_start(self, spec: SpecBase) -> None:
        self.ledger.append(
            "run_start",
            {
                "hwc_version": __version__, "spec_digest": spec.digest(),
                "spec_yaml_blob": self.ledger.put_blob(spec.to_yaml()), "domain": self.plugin.name,
                "design_model": self.llm.model_id, "oracle_model": self.oracle_llm.model_id,
                "tool_versions": self._tool_versions(), "acceptance_salt": self._salt,
                "config": self.cfg.model_dump(mode="json"),
            },
        )

    def _tool_versions(self) -> dict[str, str]:
        try:
            return self.plugin.tool_versions(self.runner)
        except Exception:  # noqa: BLE001
            return {}

    def _export(self, spec: SpecBase, st: _State) -> list[ExportedArtifact]:
        assert st.design and st.report and st.oracle
        outdir = self.run_dir / "artifacts"
        outdir.mkdir(parents=True, exist_ok=True)
        arts = self.plugin.export(spec, st.design, st.report, outdir, st.oracle, self.runner)
        if self.cfg.loop.physical:
            for stage in self.plugin.physical_stages():
                why = stage.available(self.runner)
                if why:
                    st.extra_caveats.append(f"physical stage '{stage.name}' skipped: {why}")
                    continue
                try:
                    arts += stage.run(spec, st.design, outdir, self.runner)
                except Exception as e:  # noqa: BLE001
                    st.extra_caveats.append(f"physical stage '{stage.name}' failed: {e}")
        for a in arts:
            p = outdir / a.path
            if p.is_file():
                a.sha256 = hashlib.sha256(p.read_bytes()).hexdigest()
            self.ledger.append("artifact", a.model_dump())
        return arts

    def _finish(self, spec: SpecBase, st: _State) -> RunResult:
        claims: list[str] = []
        caveats: list[str] = []
        if st.status == RunStatus.VERIFIED and st.report and st.oracle:
            oc, ov = st.oracle.assurance()
            claims = [*st.report.claims, *oc]
            caveats = [*st.report.caveats, *ov, "not formally verified"]
        caveats += st.extra_caveats
        if st.status != RunStatus.VERIFIED and st.last_candidate and st.last_report:
            d = self.run_dir / "last_candidate"
            d.mkdir(exist_ok=True)
            for rel, text in st.last_candidate.files.items():
                (d / rel).write_text(text, encoding="utf-8")
        final_report = st.report if st.status == RunStatus.VERIFIED else st.last_report
        result = RunResult(
            run_id=self.run_id, status=st.status, stop_reason=st.stop, message=st.message,
            spec_digest=spec.digest(), design_digest=st.design.digest() if st.design else None,
            metrics=final_report.metrics if (final_report and st.status == RunStatus.VERIFIED) else {},
            baseline_metrics=st.baseline, score=st.score, iterations=st.iterations,
            llm_calls=self.budget.llm_calls, tokens=self.budget.tokens_used, elapsed_s=round(self.budget.elapsed, 2),
            confidence=confidence_statement(claims, caveats) if st.status == RunStatus.VERIFIED else "",
            claims=claims, caveats=caveats, artifacts=st.artifacts, run_dir=str(self.run_dir),
        )
        write_reports(self.run_dir, spec, result, final_report)
        self.ledger.append("run_end", {"status": result.status.value, "stop_reason": result.stop_reason.value,
                                       "design": result.design_digest, "tokens": result.tokens, "llm_calls": result.llm_calls,
                                       "metrics": result.metrics, "confidence": result.confidence,
                                       "report_sha256": sha256_text((self.run_dir / "report.json").read_text(encoding="utf-8"))})
        return result