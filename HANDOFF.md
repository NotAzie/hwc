# HANDOFF: for the second AI model

## 0. Read this first
- **Audit status (Python 3.14, host without EDA tools):** `pip install -e .` succeeds; `pytest -q` gives
  **52 passed, 1 skipped**; `hwc validate` accepts all four example specs; the zero-install toy pipeline
  (`hwc build examples/toy/add8.yaml --provider scripted --script examples/toy/add8.script`) completes
  VERIFIED with an intact ledger. Copy-paste defects found in this checkout were fixed: the toy spec had a
  pasted `### FILE:` manifest appended (and its `.script` was empty), `alu8.yaml` had an unquoted comma in
  a flow-map description, `hwc.example.toml` placed `runs_dir` inside `[loop]` (rejected by
  `extra="forbid"`), and one testbench unit test counted `%h` outside the `$fscanf` line.
- **The RTL end-to-end test has now been executed** in a disposable Debian container with
  `iverilog`/`yosys`/`verilator`: **53 passed, 0 skipped**, including `test_counter_end_to_end`
  (lint -> interface -> RTL sim -> synth -> constraints -> gate-level netlist sim -> hidden acceptance).
  This exposed and fixed a real version drift: older Yosys needs `proc` before `write_json`, otherwise
  `interface` fails with “contains processes, which are not supported by JSON backend”. The netlist-sim
  claim now says “netlist” explicitly. Reproduce with:
  `docker run --rm -v "$PWD":/w -w /w debian:bookworm-slim bash -lc 'apt-get update -qq && apt-get install -y -qq iverilog yosys verilator python3 python3-venv && python3 -m venv /opt/venv && /opt/venv/bin/pip -q install pydantic pyyaml httpx typer pytest && PYTHONPATH=/w/src /opt/venv/bin/pytest -q -p no:cacheprovider'`.
- **Hardening added after the audit:** YAML duplicate keys are rejected instead of silently overwritten;
  RTL/Toy specs require at least one checked vector and a nonzero hidden-acceptance set; a simulation whose
  golden model marks every checked output as don't-care (`None`) is an oracle failure, not a pass; Toy port
  widths are validated to 1..1024.
- Test tiers: `test_engine_toy.py` and the unit tests need no EDA tools and run anywhere.
- **PCB has now been exercised against real atopile 0.15.9 and KiCad 10.0.8**, in addition to the
  `FakeRunner` chain in `tests/test_pcb_engine.py`. Real drift found and fixed:
  atopile's standard-library passives expose `unnamed[0]`/`unnamed[1]`, **not** `p1`/`p2`; part picking
  rejects exact parameters (it wants an interval, e.g. `10kohm +/- 1%`); and atopile 0.15.x part picking
  requires `ato auth login` (0.16+ is app-only), so an unauthenticated/offline run stops there.
  `Component.tolerance` makes the interval explicit (required with an exact `value`), and `prompts.py`
  emits a complete spec-tailored `.ato` skeleton (`unnamed[index]`, the spec's tolerance), and the
  build gate aborts with `StopReason.ENVIRONMENT` on the sign-in/DNS failures instead of looping the model.
  Real KiCad DRC on the bundled ESP32 board reported 85 violations and `parse_kicad_report` read them
  (41 errors/44 warnings); `parse_board_netlist` read that board as 36.21 x 26.77 mm, 2 layers, 26 nets,
  112 pads. `ato build` writes `build/builds/<target>/<target>.kicad_pcb` plus BOM CSV/JSON, applies nets to
  footprint pads, and emits **no** `.net` and no `.kicad_sch`; connectivity falls back to board-pad
  extraction and ERC remains spec-derived. Parts are identified by designator, so specs should set `reference`.
  A full divider board still requires an authenticated atopile (or 0.16+) at the picking stage.

## 1. Mental model
`Spec(YAML, typed) -> design LLM -> [Gate...] -> failure report -> repair LLM -> ... -> acceptance -> optimize ratchet -> export`.
- `core/loop.py::Engine` is domain-agnostic and owns: budgets, patch-first generation + whole-file
  fallback, verification orchestration, plateau detection, hidden-seed acceptance, ratchet optimization, ledger, export.
- A domain = `HardwareDomainPlugin` (`core/plugin.py`): spec model, prompts, `build_oracle`, `gates`, `export`, `doctor`.
- Oracle = independent source of truth built from the **spec only**. RTL: LLM-authored Python golden model, cross-checked against
  author-provided `expect` values, run in `core/sandbox.py`.
- PCB oracle is **deterministic**: the validated spec's nets are compared against the compiled connectivity (a netlist artifact
  when present, otherwise the board's footprint pads). ERC/DRC are KiCad CLI gates (ERC falls back to spec-derived electrical
  rules when the toolchain emits no schematic), and DRC enforces the spec's clearance/track/drill limits through a generated
  `.kicad_dru`.
- Testbench is **harness-generated** (`rtl/testbench.py`, stimulus-file driven), not LLM-written. Deliberate: it removes testbench
  bugs as a failure mode for small models. The LLM's authorship is the golden model (+ optional directed vectors).

## 2. SACRED: do not change without a version bump + migration
1. **Spec schema**: `SpecBase` (`spec/base.py`) and `RTLSpec` (`domains/rtl/spec.py`): field names, `extra="forbid"`, semantics
   (cycle contract: outputs sampled before the next rising edge; unmentioned directed inputs hold; reset is a raw level).
   PCB (`domains/pcb/spec.py`): component `instance` names are the connectivity contract; a pin belongs to exactly
   one net; power/ground voltage semantics and the mandatory-ground rule are validated. Add fields only as optional
   with defaults; bump `schema_version` for breaking changes.
2. **Plugin contract**: `HardwareDomainPlugin`, `Gate`, `Oracle`, `PhysicalStage`, `GateContext`, `OracleContext` in `core/plugin.py`
   and the data types in `core/types.py`.
3. **Loop invariants** (docstring atop `core/loop.py`): I1 optimization only after full gates + hidden-seed acceptance;
   I2 optimization is a ratchet (every candidate re-passes ALL gates + acceptance, `best` only moves to a strictly better verified design);
   I3 the oracle never sees designs and the design LLM never sees oracle internals; I4 everything is ledgered.
4. **Ledger format**: `core/ledger.py` (JSONL, hash chain, `EVENT_TYPES`, `LEDGER_FORMAT_VERSION`). Append-only; add event types or
   `data` keys, never mutate or remove existing ones. `hwc ledger verify` must keep working on old ledgers.

## 3. Negotiable (expand freely)
Finish the CAD plugin; add a KiCad schematic export so `sch erc` can replace the spec-derived ERC on PCB runs; few-shot
libraries per domain; more anti-cheating; web trace viewer / MCP server over the library API; more tests; prompt tuning;
better metrics; resume support; parallel candidate evaluation.

## 4. File map (where to look)
- `core/loop.py` engine | `core/prompts.py` generic repair/optimize prompts | `core/patching.py` SEARCH/REPLACE
- `core/sandbox.py` golden-model sandbox | `core/ledger.py` | `core/toolchain.py` (`ToolRunner`, `FakeRunner`, `probe`)
- `domains/rtl/{spec,prompts,stimulus,testbench,oracle,gates,plugin,physical}.py` reference domain
- `domains/toy` zero-install domain (also the template for a minimal plugin)
- `domains/pcb/` atopile domain: `spec.py` (strict nets/pins/board), `gates.py` (source/build/netlist/connectivity/
  erc/drc/board_rules), `netlist.py` (tolerant JSON + KiCad S-expression reader), `kicad.py` (board metrics, DRC/ERC
  reports, `.kicad_dru` rules), `oracle.py` (deterministic connectivity/electrical), `physical.py` (Gerbers/drill)
- `domains/cad` planned hook
- `llm/` Ollama + OpenAI-compatible + scripted clients, strict code extraction (`<think>` stripping, fence handling)

## 5. Adding a new domain (checklist)
1. `domains/<name>/spec.py`: `class XSpec(SpecBase)` with `domain: Literal["<name>"]`, strict sub-models, cross-field validators.
2. Subclass `HardwareDomainPlugin` (or replace the `PlannedDomainPlugin` stub). Set `name`, `spec_model`, `metrics`
   (names usable in `optimization.objectives`), `code_langs`.
3. `system_prompt/render_spec/primary_filename/extract_design/spec_authoring_guide`: render from the **validated spec**, never raw NL;
   put the interface skeleton in the prompt (RTL does this with a generated module header).
4. `build_oracle`: use `core.oracle_loop.build_validated` (ask -> extract -> validate -> feed problems back). Validate the oracle against
   anything the spec author asserted. Report honest `assurance()` claims/caveats.
5. `gates()`: ordered hard gates returning `GateResult` (use `claims` for what was shown, `caveats` for what was not;
   set `failed_items` to a real count so plateau detection works; put the metrics optimization needs in `metrics`).
   Raise `ToolMissingError` for missing tools (engine aborts as ENVIRONMENT; never loop the LLM on it).
6. `export()` real artifacts; optional `physical_stages()` (must never gate correctness).
7. `doctor()` with `probe()`. Register in `domains/__init__.py` (or the `hwc.domains` entry point for third-party packages).
8. Tests: copy `test_engine_toy.py` (scripted LLM, no tools) + one `FakeRunner` or marker-gated integration test.
- PCB (implemented: see `domains/pcb`): a netlist-first domain you can copy. atopile source -> `ato build` -> connectivity
  (netlist artifact or board pads) -> oracle -> spec-derived ERC (KiCad `sch erc` when a schematic exists) -> `kicad-cli pcb
  drc` (hard, with the spec's limits written to `.kicad_dru`) -> board geometry metrics. No LLM in the oracle.
- CAD sketch: build123d (sandboxed Python) -> solid validity -> STEP -> gmsh -> CalculiX vs stress/deflection limits.

## 6. Next steps (priority order)
**P0: make it run on Arch**
- `pacman -S iverilog yosys verilator`; run `pytest -x`; fix parser drift. Likely spots: `parse_stat_json` (Yosys layout varies),
  the `tee -o ... stat -json` script in `SynthGate`, Verilator regex, `$fscanf` hex width handling in `testbench.py`.
- Run `examples/rtl/counter4.yaml` and `alu8.yaml` against qwen2.5-coder:14b and a frontier API; record failure modes in the ledger.
- PCB: atopile 0.15.9 and KiCad 10.0.8 were installed here (isolated venv + per-user Flatpak). A real
  `hwc build examples/pcb/divider.yaml --provider ollama --model qwen2.5-coder:3b` now writes a correct
  design, passes atopile's electrical-design stage, and aborts at part picking because 0.15.x requires
  `ato auth login`. To finish a board: authenticate (or use 0.16+), rerun, and route the layout before
  expecting DRC to pass (atopile syncs footprints/nets but does not route). Build outputs land in
  `build/builds/<target>/`; connectivity comes from board pads when no `.net` exists. On a headless host,
  `kicad-cli` from Flatpak only sees paths under `$HOME` (`--filesystem=home`), not `/tmp`.
**P1: hardening**
- **Real sandbox** for golden models (rootless container / nsjail / bwrap). Current one is AST whitelist + rlimits only: best-effort.
- **Static timing**: `constraints.target_clock_mhz` is recorded but NOT enforced (no STA). Add OpenSTA or Yosys `sta` (+ liberty) as a gate;
  until then reports carry the caveat. Consider replacing the generic `abc` mapping with a real liberty (sky130) for meaningful area.
- **Oracle self-consistency**: sample N>=2 golden models independently, diff on random vectors, flag/regenerate disagreements
  (strong defence against a wrong-but-confident golden model). Also mid-run oracle repair: today a golden crash on new vectors aborts the run (ORACLE_FAILED).
- **Formal equivalence/properties**: Yosys `equiv`/SymbiYosys for small blocks to upgrade "simulation evidence" to proofs; the confidence statement must change accordingly.
- **Anti-cheating**: add structural checks (reject giant constant tables / `case` over concrete stimulus values), mutation testing of the DUT
  against the vectors (are the tests sensitive?), coverage-guided stimulus (Verilator `--coverage`), X-propagation checks.
- **Bigger designs**: sync FIFO / UART need protocol-aware stimulus (backpressure, framing). Add a `verification.scenarios` section to `RTLSpec`
  (optional, additive) and corresponding stimulus generators; allow multi-file designs (patch format already supports `FILE:` headers).
**P2: product surface**
- Resume/replay from a ledger (`hwc replay`), run comparison, cost accounting per model, parallel candidates in optimization.
- Optimization is single-trajectory greedy; consider beam/Pareto with the same ratchet invariant.
- Prompt library: few-shot examples per domain, Ollama `Modelfile` variants, JSON-grammar/constrained decoding for the edit format on 7B models.
- MCP server + web trace viewer built **only** on `Engine`, `Ledger.read`, and `RunResult`.
- Native Amaranth hook: a second code language for `rtl` that generates Verilog via `amaranth.back.verilog` before the same gates.

## 7. Known gaps and risks
- Verification is simulation-based vs an LLM-authored golden model. A confidently wrong golden model that also contradicts no author
  vector will pass. This is why `assurance()` caveats and "not formally verified" are always printed. Do not remove them.
- Sequential designs must declare a reset in v1 (validator enforces it); asynchronous-reset semantics in the golden prompt are lightly tested.
- Netlist simulation uses Yosys `write_verilog` (expression form), so it needs no `simcells.v`; if iverilog cannot compile it the gate is
  skipped with a disclosed caveat rather than blaming the model.
- `OpenLaneStage` is untested and may need PDK/volume options; it is optional and failure there is recorded as a caveat, never a gate failure.
- `GateResult.failed_items` drives plateau detection; gates that leave it at 1 for "many failures" will make the loop stop too early.
- Prompts are untuned. Expect to iterate on `SYSTEM_RTL`, `golden_system`, and the repair text with real 7B-14B output.
- PCB ERC is spec-derived unless the toolchain emits a `.kicad_sch`. atopile is netlist/board-first, so `kicad-cli sch erc`
  is often not applicable; the gate says which one ran and must never claim KiCad ERC when the internal rules ran.
- atopile 0.15.x part picking requires an account and network access; the gate now aborts the run (environment stop)
  rather than asking the model to repair a design that is not at fault. Exact parameter values are also rejected during
  picking, so `Component.tolerance` is required with an exact `value` (e.g. `tolerance: 1%`) and is rendered into the
  `.ato` template; a value already written as `10kohm +/- 1%` needs no separate tolerance.
- PCB DRC requires a layout. `verification.require_layout: true` (default) deliberately fails a netlist-only run; atopile's
  layout/routing is not driven by this CLI, so a run needs a pre-routed board, or the spec must opt out explicitly and then
  no DRC claim is made.
- `domains/pcb/netlist.py` is format-tolerant (JSON shapes + KiCad S-expressions) but not omnipotent, and real atopile
  (0.15.9) emits no netlist at all: the authoritative source is the board's footprint pads, parsed by
  `kicad.py::parse_board_netlist`. That identifies parts by designator, so a spec with no `reference` cannot be matched to
  a real board; the diagnostics should tell the user to add one. A real KiCad 9 board is parsed in this checkout's manual
  checks, but there is no committed real-build fixture yet; add one when an authenticated atopile run is available.

## 8. Conventions
Python 3.11+, `from __future__ import annotations`, pydantic v2 models for anything persisted, no new runtime deps without a reason
(allowed: pydantic, pyyaml, httpx, typer), all subprocesses via `ToolRunner`, all LLM calls via `Engine._ask`/`OracleContext.ask`
(budget + ledger), all failures to the LLM as `Diagnostic`s with concrete numbers (inputs, got/expected, limits), never prose-only.

## 9. State of this checkout

**Verified here:** packaging install, spec loading/validation for `examples/**`, the full `toy` engine path
(oracle build -> failing draft -> repair -> hidden-seed acceptance -> optimization ratchet -> export), the full
**PCB** gate chain against a fake `ato`/`kicad-cli` (build -> connectivity from a netlist *or* board pads -> ERC ->
DRC -> board rules, plus hard-failure paths for shorts, DRC violations, ERC violations and a missing layout), CLI
(`validate`, `domains`, `doctor`, `build`, `ledger verify/summary`), the ledger hash chain, patching, code
extraction, sandbox escape denials, and the testbench/stimulus renderers.
**Also verified with real tools:** KiCad 10.0.8 `kicad-cli pcb drc` + our JSON parser on the bundled ESP32
board (85 violations parsed), board metrics/connectivity on that same board, atopile 0.15.9 `ato build` on a
scratch divider (electrical design passes; picking requires sign-in), and a real Ollama run
(`qwen2.5-coder:3b`) that produced a valid `main.ato` and reached atopile picking. A llama3.1:8b run was also
attempted; it ignored the `.ato` grammar (braces/`new Resistor(p1, p2)`), which is why the prompt now includes a
concrete file skeleton.
**RTL with real tools:** the entire RTL gate chain and E2E ran in a Debian container
(`iverilog`/`yosys`/`verilator`); 53 tests passed. The host still has no EDA binaries, so the EDA test
skips locally. OpenLane was not run.
**Not verified here:** OpenLane, a fully built/routed PCB (atopile picking is blocked by sign-in/network),
KiCad ERC (no schematic is emitted), and CAD (planned hook).

**Deliberate design decisions — do not silently reverse:**
- The testbench is harness-generated from the spec + stimulus file, not LLM-authored. This removes a whole
  failure class for small models. The LLM still authors the golden model and the directed vectors.
- Repair is patch-first (SEARCH/REPLACE) with automatic whole-file fallback. Acceptance uses a hidden salted
  seed the design LLM never sees.
- The oracle is built from the spec alone and is never shown a candidate design.
- Reports always carry caveats plus "not formally verified". Keep them.

**Directory tree:**
```
hwc/
  pyproject.toml  hwc.example.toml  Modelfile.template  README.md  HANDOFF.md
  src/hwc/
    __init__.py  __main__.py  cli.py  config.py  errors.py
    core/  loop.py plugin.py types.py ledger.py sandbox.py toolchain.py patching.py
           prompts.py report.py budget.py oracle_loop.py registry.py util.py
    spec/  base.py loader.py nl.py
    llm/   base.py ollama.py openai_compat.py scripted.py extract.py factory.py _http.py
    domains/ __init__.py
             rtl/  spec.py prompts.py stimulus.py testbench.py oracle.py gates.py plugin.py physical.py
             toy/  plugin.py
             pcb/  spec.py plugin.py gates.py oracle.py netlist.py kicad.py sexpr.py prompts.py physical.py
             cad/  __init__.py   (planned hook)
  examples/  toy/{add8.yaml,add8.script}  rtl/{counter4.yaml,alu8.yaml}  pcb/divider.yaml
  tests/     test_engine_toy.py test_rtl_unit.py test_rtl_e2e.py test_patching.py
             test_ledger.py test_extract.py test_pcb_unit.py test_pcb_engine.py
```