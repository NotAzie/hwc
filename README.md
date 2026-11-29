# hwc — an AI compiler for the physical world

[![CI](https://github.com/NotAzie/hwc/actions/workflows/ci.yml/badge.svg)](https://github.com/NotAzie/hwc/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**Describe what the hardware must do. `hwc` makes a model write the source, then compiles, simulates,
synthesizes and measures it — feeding exact failures back until the design is correct and small.**

The output is not a chat transcript. It is real artifacts: a gate-level netlist, a verification kit and
reports for RTL, or atopile source, a compiled netlist, a KiCad board and ERC/DRC reports for PCBs.

```console
$ hwc build examples/rtl/counter4.yaml --provider ollama --model qwen2.5-coder:14b
...
VERIFIED  counter4  cells=7  (18 iterations, 4 repairs, 2 optimizations)
```

---

## Why this exists

Code generation is easy to demo and hard to trust. Hardware makes that gap expensive: a plausible-looking
Verilog module that is off by one cycle costs a respin. `hwc` is built around one rule — **the model does not
get to grade its own homework**:

- **A strict, typed spec is the contract.** YAML validated with Pydantic, `extra="forbid"`, semantic
  cross-checks per domain. Duplicate keys are rejected, not silently collapsed.
- **The oracle is independent.** It is built from the spec alone, never shown a candidate design, and runs
  in a sandbox. RTL uses an LLM-authored golden model cross-checked against author-supplied vectors; PCB
  connectivity is checked deterministically against the compiled netlist.
- **The testbench is generated, not authored.** The harness writes the stimulus and sampling logic from the
  spec, removing a whole class of self-consistent testbench bugs for small models.
- **Repair is patch-first.** Failures come back as structured diagnostics with concrete numbers (inputs,
  expected vs. got, limits), applied as `SEARCH/REPLACE` edits with a whole-file fallback.
- **Optimization is a ratchet.** A smaller design is only accepted if it re-passes *every* gate and the
  hidden acceptance set; otherwise the previous best is kept.
- **Everything is ledgered.** Append-only JSONL with a hash chain — `hwc ledger verify` proves the run was
  not edited after the fact.

## Architecture

```
Spec (YAML, typed) ──► design LLM ──► gates ──► failure report ──► repair LLM ──┐
                          ▲                                                     │
                          └─────────────────────────────────────────────────────┘
                                                                                │
              hidden-seed acceptance ──► optimization ratchet ──► export ──► artifacts
```

The engine (`core/loop.py`) is domain-agnostic and owns budgets, patch-first generation, verification
orchestration, plateau detection, hidden-seed acceptance, the ratchet, the ledger and export. A domain is a
plugin (`core/plugin.py`) that supplies a spec model, prompts, an oracle, ordered gates, export and doctor
checks.

| Domain | Backend | Status |
| --- | --- | --- |
| `rtl` | `iverilog`, `yosys`, `verilator` | **Reference pipeline** — lint → interface → simulation → synthesis → constraints → gate-level netlist simulation → hidden acceptance |
| `pcb` | `atopile`, `kicad-cli` | Connectivity oracle, `ato build`, hard DRC with spec limits; a routed board still needs an authenticated atopile |
| `toy` | none (pure Python) | Zero-install end-to-end demo; also the template for a minimal plugin |
| `cad` | build123d / CalculiX (planned) | Registered hook, not implemented |

## Install

Requires Python 3.11+.

```bash
git clone https://github.com/NotAzie/hwc.git
cd hwc
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
hwc doctor        # shows which EDA tools each domain can find
```

Releases are published to PyPI as **`hwc-compiler`** (`hwc` was already taken by an unrelated package); the
import package and CLI are still `hwc`. Once a release exists, `pip install hwc-compiler` gives you the same
`hwc` command.

EDA toolchains are separate installs; `hwc doctor` tells you what is missing:

```bash
# Arch
sudo pacman -S iverilog yosys verilator
# Debian / Ubuntu
sudo apt install iverilog yosys verilator
# macOS
brew install icarus-verilog yosys verilator
```

RTL tests are marked `eda` and skip automatically when the binaries are absent. PCB runs additionally want
`kicad-cli` and atopile (`uv tool install atopile`, then `ato auth login` for 0.15.x part picking).

## Quickstart

The `toy` domain needs no EDA tools and no model — it replays a recorded scripted LLM, so you can see the
whole loop (failing draft → diagnostics → repair → hidden acceptance → ratchet) in a few seconds:

```bash
hwc build examples/toy/add8.yaml --provider scripted --script examples/toy/add8.script
```

Real RTL, against a local model:

```bash
ollama pull qwen2.5-coder:14b
hwc build examples/rtl/counter4.yaml --provider ollama --model qwen2.5-coder:14b
```

Any OpenAI-compatible endpoint (OpenAI, vLLM, llama.cpp, LM Studio, …):

```bash
export OPENAI_API_KEY=...
hwc build examples/rtl/alu8.yaml --provider openai --model gpt-4.1
```

Plain English → draft spec. The draft is *not* buildable until you review it and either set
`meta.status: approved` or pass `--accept-draft`:

```bash
hwc draft "a synchronous FIFO, 8 bits wide, 16 deep, with full/empty flags" -o fifo.yaml
```

Every run writes a self-contained directory:

```
runs/<id>/
  ledger.jsonl      append-only, hash-chained event log
  blobs/            content-addressed sources and responses
  iterations/       each candidate, its gate results and diagnostics
  artifacts/        exported RTL / netlist / board / reports
  report.json       machine-readable run result
  report.md         human-readable summary with claims and caveats
```

## Writing a spec

Specs are small, strict and declarative. Validation is the first gate, so mistakes are caught before any
model tokens are spent.

```yaml
schema_version: "1"
name: counter4
domain: rtl
description: 4-bit up counter with enable and synchronous active-low reset.
interface:
  clock: {name: clk, period_ns: 10}
  reset: {name: rst_n, active_low: true, synchronous: true}
  ports:
    - {name: en, direction: input, width: 1}
    - {name: count, direction: output, width: 4}
behavior:
  kind: sequential
  summary: Counts up by one on each clock edge when en is 1, wrapping from 15 to 0.
  rules:
    - When rst_n is low at a clock edge, count becomes 0.
    - Otherwise, when en is 1, count increments by one modulo 16.
  reset_behavior: count is 0 after reset.
verification:
  directed:
    - name: count_up
      steps:
        - {inputs: {en: 1}, expect: {count: 0}}
        - {inputs: {en: 1}, expect: {count: 1}}
optimization:
  objectives:
    - {metric: cells, direction: minimize}
  max_iterations: 3
```

```bash
hwc validate counter4.yaml          # schema + semantic checks
hwc schema rtl > rtl.schema.json    # JSON Schema for editor autocomplete
```

## CLI

| Command | Purpose |
| --- | --- |
| `hwc build <spec>` | Compile a spec into verified artifacts |
| `hwc draft "<text>"` | Natural language → draft spec for review |
| `hwc validate <spec>` | Validate schema and domain semantics |
| `hwc domains` | List registered domain plugins |
| `hwc schema <domain>` | Print the domain's JSON Schema |
| `hwc doctor` | Probe external tools for every domain |
| `hwc ledger verify\|summary <run>` | Verify the hash chain / summarize a run |

`hwc build` accepts `--provider`, `--model`, `--base-url`, `--script`, `--config`, `--runs-dir`,
`--max-iterations`, `--token-cap`, `--wall-clock`, `--no-patch`, `--accept-draft`, `--physical` and `--quiet`.
See `hwc.example.toml` for the config file format.

## How verification works

**RTL.** Lint and interface checks, cycle-accurate simulation of the candidate against the golden model,
synthesis with area/timing metrics, constraint checks, gate-level (post-synthesis) netlist simulation, then
acceptance on a hidden salted seed the design model never sees. Reports always state that this is
simulation evidence, not formal proof.

**PCB.** `ato build` must succeed; connectivity is read from a compiled netlist when one exists, otherwise
from the board's footprint pads (atopile applies nets to the layout but emits no `.net`). A deterministic
oracle compares that against the spec's declared nets — a split net, a short, a missing component or an
unconnected pin is a hard failure. DRC runs `kicad-cli pcb drc` with the spec's clearance/track/drill limits
written to a `.kicad_dru` so they are actually enforced. Because atopile emits no schematic, ERC falls back
to spec-derived electrical rules and the report says so rather than claiming KiCad ERC.

## Testing

```bash
pytest                     # 52 passed, 1 skipped without EDA tools
pytest -m eda              # only the RTL end-to-end suite
```

The unit and engine suites need no external tools; the RTL end-to-end test is skipped unless `iverilog`,
`vvp` and `yosys` are installed. CI runs both tiers on Ubuntu — one job without EDA tools and one with
`iverilog`/`yosys`/`verilator` — so the "skip" path and the real path are both exercised.

## Project layout

```
src/hwc/
  cli.py config.py errors.py
  core/      loop engine, plugin contract, ledger, sandbox, toolchain, patching, reporting
  spec/      YAML loader (strict), base models, NL drafting
  llm/       Ollama, OpenAI-compatible, scripted clients + strict code extraction
  domains/
    rtl/     spec, prompts, stimulus, testbench, oracle, gates, plugin, physical
    toy/     zero-install domain
    pcb/     spec, gates, netlist reader, KiCad reports/rules, oracle, physical
    cad/     planned hook
examples/    toy add8, RTL counter4/alu8, PCB divider
tests/       engine, RTL unit + E2E, PCB unit + engine, patching, ledger, extraction
```

`HANDOFF.md` documents the architecture contract, the invariants that must not change silently, and the
known gaps. Read it before modifying the spec schema, plugin contract, loop invariants or ledger format.

## Design constraints

- Runtime dependencies stay small: `pydantic`, `pyyaml`, `httpx`, `typer`. No framework.
- All subprocesses go through `ToolRunner`; all model calls go through the budgeted, ledgered path.
- Missing tools are an *environment* stop, never a reason to ask the model to repair a design it did not break.
- Claims in reports are exact. Anything unverified is printed as a caveat, and every RTL report says
  "not formally verified".

## Limitations

- Verification is simulation-based against an LLM-authored golden model. A confidently wrong golden model
  that also contradicts no author vector can pass; this is why caveats are always printed.
- No static timing analysis yet: `target_clock_mhz` is recorded but not enforced.
- `OpenLaneStage` is optional and untested. CAD is a planned hook.
- PCB ERC is spec-derived until the toolchain emits a schematic; a fully routed board requires an
  authenticated atopile at the picking stage.

## Contributing

Issues and pull requests are welcome. Run `pytest` before opening a PR; if you touch a domain, add a
scripted-LLM engine test (see `tests/test_engine_toy.py`) so it runs without EDA tools. Changes to the spec
schema, plugin contract, loop invariants or ledger format need a version bump and a migration note.

### Releasing

Publishing is triggered by pushing a version tag, and the tag must match `version` in `pyproject.toml`:

```bash
git tag -a v0.1.0 -m "hwc 0.1.0"
git push origin v0.1.0
```

`.github/workflows/publish.yml` then runs the tests, builds the sdist and wheel, validates the metadata with
`twine check --strict`, smoke-tests the wheel in a clean venv, and uploads to PyPI via
[trusted publishing](https://docs.pypi.org/trusted-publishers/) (OIDC, no API token stored). The workflow needs
a trusted-publisher entry on PyPI for project `hwc-compiler` pointing at this repository, workflow
`publish.yml` and environment `pypi`; create the `pypi` environment in the repository settings.

## License

[MIT](LICENSE)
