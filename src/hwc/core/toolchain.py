"""External-tool access behind an injectable runner (real subprocess or a fake for tests)."""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..errors import ToolMissingError

INSTALL_HINTS = {
    "iverilog": "pacman -S iverilog",
    "vvp": "pacman -S iverilog",
    "yosys": "pacman -S yosys",
    "verilator": "pacman -S verilator",
    "docker": "pacman -S docker",
    "openlane": "pip install openlane",
    "ato": "uv tool install atopile (or pip install atopile)",
    "kicad-cli": "pacman -S kicad (headless: flatpak install --user flathub org.kicad.KiCad)",
}


@dataclass
class ProcResult:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False

    @property
    def output(self) -> str:
        return self.stdout + (("\n" + self.stderr) if self.stderr else "")


@dataclass
class ToolStatus:
    name: str
    found: bool
    required: bool
    path: str | None = None
    version: str | None = None
    hint: str = ""


class ToolRunner(Protocol):
    def has(self, tool: str) -> bool: ...

    def run(self, argv: Sequence[str], *, cwd: Path, timeout_s: float = 120.0) -> ProcResult: ...


def _txt(x: object) -> str:
    if x is None:
        return ""
    return x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x)


class SubprocessRunner:
    def has(self, tool: str) -> bool:
        return shutil.which(tool) is not None

    def run(self, argv: Sequence[str], *, cwd: Path, timeout_s: float = 120.0) -> ProcResult:
        exe = shutil.which(argv[0])
        if exe is None:
            raise ToolMissingError(argv[0], INSTALL_HINTS.get(argv[0], ""))
        t0 = time.monotonic()
        try:
            p = subprocess.run(
                [exe, *argv[1:]],
                cwd=cwd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout_s,
                check=False,
            )
            return ProcResult(list(argv), p.returncode, p.stdout, p.stderr, time.monotonic() - t0)
        except subprocess.TimeoutExpired as e:
            return ProcResult(list(argv), -9, _txt(e.stdout), _txt(e.stderr), timeout_s, timed_out=True)


class FakeRunner:
    """Test double: `handlers[tool](argv, cwd) -> ProcResult`; tools not in `handlers` are 'missing'."""

    def __init__(self, handlers: dict[str, Callable[[list[str], Path], ProcResult]]) -> None:
        self.handlers = handlers
        self.calls: list[list[str]] = []

    def has(self, tool: str) -> bool:
        return tool in self.handlers

    def run(self, argv: Sequence[str], *, cwd: Path, timeout_s: float = 120.0) -> ProcResult:
        if argv[0] not in self.handlers:
            raise ToolMissingError(argv[0])
        self.calls.append(list(argv))
        return self.handlers[argv[0]](list(argv), cwd)


def probe(
    runner: ToolRunner, name: str, version_args: Sequence[str], *, required: bool, hint: str = ""
) -> ToolStatus:
    hint = hint or INSTALL_HINTS.get(name, "")
    if not runner.has(name):
        return ToolStatus(name=name, found=False, required=required, hint=hint)
    version = ""
    try:
        r = runner.run([name, *version_args], cwd=Path.cwd(), timeout_s=15)
        version = (r.output.strip().splitlines() or [""])[0][:90]
    except Exception:  # noqa: BLE001 - doctor must never crash
        pass
    return ToolStatus(name=name, found=True, required=required, path=shutil.which(name), version=version)