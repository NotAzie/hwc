from __future__ import annotations

import json
import secrets
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

import typer

from .config import HWCConfig, LLMConfig, load_config
from .core.ledger import Ledger
from .core.loop import Engine
from .core.registry import available_plugins, get_plugin
from .core.toolchain import SubprocessRunner
from .core.types import RunStatus
from .errors import HWCError
from .llm.factory import make_llm
from .spec.loader import load_spec
from .spec.nl import draft_spec

app = typer.Typer(no_args_is_help=True, add_completion=False, help="hwc: AI compiler for the physical world")
ledger_app = typer.Typer(no_args_is_help=True, help="Inspect run ledgers")
app.add_typer(ledger_app, name="ledger")


def _cfg(config: Optional[Path], provider: Optional[str], model: Optional[str], base_url: Optional[str],
         script: Optional[Path]) -> HWCConfig:
    cfg = load_config(config)
    upd: dict = {}
    if provider:
        upd["provider"] = provider
    if model:
        upd["model"] = model
    if base_url:
        upd["base_url"] = base_url
    if script:
        upd["script_path"] = str(script)
    if upd:
        cfg = cfg.model_copy(update={"llm": cfg.llm.model_copy(update=upd)})
    return cfg


@app.command()
def doctor(domain: Annotated[Optional[str], typer.Option(help="Limit to one domain")] = None) -> None:
    """Check external tools for every registered domain."""
    runner, bad = SubprocessRunner(), False
    for name, cls in sorted(available_plugins().items()):
        if domain and name != domain:
            continue
        plugin = cls()
        typer.echo(f"[{name}] {plugin.title}" + ("" if plugin.implemented else "   (planned, not implemented)"))
        for s in plugin.doctor(runner):
            state = "ok" if s.found else ("MISSING" if s.required else "absent")
            extra = (s.version or "") if s.found else s.hint
            typer.echo(f"   {state:8} {s.name:10} {extra}")
            if s.required and not s.found and plugin.implemented:
                bad = True
    raise typer.Exit(1 if bad else 0)


@app.command()
def domains() -> None:
    """List registered domain plugins."""
    for name, cls in sorted(available_plugins().items()):
        typer.echo(f"{name:6} {'implemented' if cls.implemented else 'planned    '}  {cls.title}")


@app.command()
def schema(domain: Annotated[str, typer.Argument(help="Domain name")] = "rtl") -> None:
    """Print the JSON Schema of a domain's spec."""
    typer.echo(json.dumps(get_plugin(domain).spec_model.model_json_schema(), indent=2))


@app.command()
def validate(spec_path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)]) -> None:
    """Validate a spec file (schema + domain semantic checks)."""
    try:
        spec = load_spec(spec_path)
        diags = get_plugin(spec.domain).validate_spec(spec)
    except HWCError as e:
        typer.echo(f"INVALID: {e}", err=True)
        raise typer.Exit(2)
    for d in diags:
        typer.echo(d.render(), err=True)
    if any(d.severity.value == "error" for d in diags):
        raise typer.Exit(1)
    typer.echo(f"OK  {spec.name} ({spec.domain})  status={spec.meta.status}  digest={spec.digest()[:16]}")


@app.command()
def draft(
    text: Annotated[Optional[str], typer.Argument(help="Plain-English requirements")] = None,
    file: Annotated[Optional[Path], typer.Option("--file", "-f", help="Read requirements from file")] = None,
    domain: str = "rtl",
    out: Annotated[Path, typer.Option("--out", "-o")] = Path("spec.draft.yaml"),
    config: Annotated[Optional[Path], typer.Option("--config", "-c")] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    script: Optional[Path] = None,
) -> None:
    """NL -> draft YAML spec. Review it, then build with --accept-draft (or set meta.status: approved)."""
    req = text or (file.read_text() if file else None)
    if not req:
        typer.echo("give requirements as an argument or --file", err=True)
        raise typer.Exit(2)
    try:
        cfg = _cfg(config, provider, model, base_url, script)
        spec = draft_spec(make_llm(cfg.llm), get_plugin(domain), req)
    except HWCError as e:
        typer.echo(f"draft failed: {e}", err=True)
        raise typer.Exit(1)
    out.write_text("# DRAFT generated from natural language - REVIEW before building.\n" + spec.to_yaml(), encoding="utf-8")
    typer.echo(f"wrote {out}. Review it, then:  hwc build {out} --accept-draft")


@app.command()
def build(
    spec_path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    config: Annotated[Optional[Path], typer.Option("--config", "-c")] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    script: Annotated[Optional[Path], typer.Option(help="scripted provider: response file")] = None,
    runs_dir: Optional[Path] = None,
    max_iterations: Optional[int] = None,
    token_cap: Optional[int] = None,
    wall_clock: Optional[float] = None,
    no_patch: bool = False,
    physical: bool = False,
    accept_draft: bool = False,
    quiet: bool = False,
) -> None:
    """Compile a spec into verified hardware artifacts."""
    try:
        cfg = _cfg(config, provider, model, base_url, script)
        b = {k: v for k, v in {"max_iterations": max_iterations, "token_cap": token_cap, "wall_clock_s": wall_clock}.items() if v is not None}
        lp = {k: v for k, v in {"patch_mode": False if no_patch else None, "physical": True if physical else None}.items() if v is not None}
        cfg = cfg.model_copy(update={"budget": cfg.budget.model_copy(update=b), "loop": cfg.loop.model_copy(update=lp)})
        spec = load_spec(spec_path)
        if spec.meta.status == "draft" and not accept_draft:
            typer.echo("spec is a DRAFT (meta.status: draft). Review it, then set `status: approved` or pass --accept-draft.", err=True)
            raise typer.Exit(2)
        plugin = get_plugin(spec.domain)
        if not plugin.implemented:
            typer.echo(f"domain '{spec.domain}' is planned, not implemented", err=True)
            raise typer.Exit(2)
        llm = make_llm(cfg.llm)
        oracle_llm = make_llm(cfg.oracle_llm) if cfg.oracle_llm else None
        run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{spec.name}-{secrets.token_hex(2)}"
        run_dir = Path(runs_dir or cfg.runs_dir) / run_id
        engine = Engine(plugin, llm, cfg, run_dir, oracle_llm=oracle_llm,
                        progress=None if quiet else (lambda m: typer.echo(m, err=True)))
        result = engine.run(spec)
    except HWCError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2)
    typer.echo(f"\nrun:        {result.run_dir}")
    typer.echo(f"status:     {result.status.value.upper()} (stop: {result.stop_reason.value})")
    typer.echo(f"effort:     {result.iterations} iteration(s), {result.llm_calls} LLM call(s), {result.tokens:,} tokens, {result.elapsed_s:.1f}s")
    if result.message:
        typer.echo(f"message:    {result.message}")
    if result.metrics:
        typer.echo("metrics:    " + ", ".join(f"{k}={v:g}" + (f" (baseline {result.baseline_metrics[k]:g})" if k in result.baseline_metrics else "")
                                              for k, v in sorted(result.metrics.items())))
    if result.confidence:
        typer.echo(f"confidence: {result.confidence}")
    for a in result.artifacts:
        typer.echo(f"  artifact  {a.path}")
    raise typer.Exit({RunStatus.VERIFIED: 0, RunStatus.FAILED: 1, RunStatus.ABORTED: 2}[result.status])


@ledger_app.command("verify")
def ledger_verify(path: Annotated[Path, typer.Argument(exists=True)]) -> None:
    """Verify the hash chain of a ledger.jsonl (or a run directory)."""
    p = path / "ledger.jsonl" if path.is_dir() else path
    ok, msg = Ledger.verify(p)
    typer.echo(("OK: " if ok else "TAMPERED: ") + msg)
    raise typer.Exit(0 if ok else 1)


@ledger_app.command("summary")
def ledger_summary(path: Annotated[Path, typer.Argument(exists=True)]) -> None:
    """Event counts, token totals and accept/reject decisions."""
    p = path / "ledger.jsonl" if path.is_dir() else path
    counts: dict[str, int] = {}
    tokens = 0
    for rec in Ledger.read(p):
        counts[rec["type"]] = counts.get(rec["type"], 0) + 1
        if rec["type"] == "llm_call":
            tokens = rec["data"]["tokens_total"]
        if rec["type"] == "decision":
            d = rec["data"]
            typer.echo(f"decision {d['label']}: {'ACCEPT' if d['accepted'] else 'reject'} ({d['reason']})")
    typer.echo(f"events: {counts}\ntokens: {tokens:,}")