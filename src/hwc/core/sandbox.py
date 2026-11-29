"""Best-effort sandbox for LLM-authored *Python* (golden models). NOT a security boundary.

Defences: separate `python -I` process, empty env, AST whitelist (no imports except math, no
dunder attribute access, no eval/exec/open/getattr...), restricted builtins, RLIMIT_CPU/AS,
wall-clock timeout. HANDOFF.md lists container-grade isolation as a hardening task.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Any

_RUNNER = r'''
import ast, builtins, io, json, resource, sys, traceback

_BANNED = {"eval","exec","compile","open","__import__","globals","locals","vars","getattr",
           "setattr","delattr","input","breakpoint","exit","quit","type","memoryview","help","dir"}
_ALLOWED_IMPORTS = {"math"}
_SAFE = ["abs","all","any","bin","bool","callable","chr","dict","divmod","enumerate","filter",
         "float","format","hex","int","isinstance","iter","len","list","map","max","min","next",
         "object","oct","ord","pow","property","range","repr","reversed","round","set","sorted",
         "staticmethod","classmethod","str","sum","super","tuple","zip","Exception","ValueError",
         "TypeError","IndexError","KeyError","ZeroDivisionError","AssertionError",
         "ArithmeticError","OverflowError","NotImplementedError","StopIteration"]

def _check(tree):
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name not in _ALLOWED_IMPORTS:
                    raise ValueError("import of '%s' is not allowed (only math)" % a.name)
        elif isinstance(n, ast.ImportFrom):
            if n.module not in _ALLOWED_IMPORTS:
                raise ValueError("import from '%s' is not allowed (only math)" % n.module)
        elif isinstance(n, ast.Attribute):
            if n.attr.startswith("__") and n.attr != "__init__":
                raise ValueError("dunder attribute access is not allowed: " + n.attr)
        elif isinstance(n, ast.Name):
            if n.id in _BANNED:
                raise ValueError("use of '%s' is not allowed" % n.id)
            if n.id.startswith("__") and n.id != "__name__":
                raise ValueError("dunder name is not allowed: " + n.id)

def _imp(name, globals=None, locals=None, fromlist=(), level=0):
    if name not in _ALLOWED_IMPORTS:
        raise ImportError(name)
    return __import__(name, globals, locals, fromlist, level)

def main():
    req = json.loads(sys.stdin.read())
    real_out = sys.stdout
    sys.stdout = io.StringIO()
    out = {"ok": False, "value": None, "error": ""}
    try:
        lim = int(req["mem_mb"]) * 1024 * 1024
        cpu = int(req["cpu_s"])
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_AS, (lim, lim))
    except Exception:
        pass
    try:
        tree = ast.parse(req["source"], "<untrusted>")
        _check(tree)
        safe = {k: getattr(builtins, k) for k in _SAFE}
        safe["__build_class__"] = builtins.__build_class__
        safe["__import__"] = _imp
        ns = {"__builtins__": safe, "__name__": "untrusted"}
        exec(compile(tree, "<untrusted>", "exec"), ns)
        env = {"ns": ns, "payload": req["payload"], "result": None}
        exec(req["driver"], env)
        out["ok"] = True
        out["value"] = env["result"]
    except BaseException:
        out["error"] = "\n".join(traceback.format_exc().splitlines()[-12:])[-2000:]
    sys.stdout = real_out
    sys.stdout.write("\n" + json.dumps(out))

main()
'''


@dataclass
class SandboxResult:
    ok: bool
    value: Any = None
    error: str = ""


def run_python_sandboxed(
    source: str,
    driver: str,
    payload: Any,
    *,
    timeout_s: float = 30.0,
    cpu_s: int = 20,
    mem_mb: int = 1024,
) -> SandboxResult:
    """Execute `source` (untrusted) then `driver` (trusted; sees `ns`, `payload`; sets `result`)."""
    req = json.dumps(
        {"source": source, "driver": driver, "payload": payload, "cpu_s": cpu_s, "mem_mb": mem_mb}
    )
    try:
        p = subprocess.run(
            [sys.executable, "-I", "-c", _RUNNER],
            input=req,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env={"PATH": "/usr/bin:/bin"},
            cwd=tempfile.gettempdir(),
        )
    except subprocess.TimeoutExpired:
        return SandboxResult(False, error=f"timed out after {timeout_s:.0f}s (infinite loop or too slow?)")
    lines = [ln for ln in p.stdout.strip().splitlines() if ln.strip()]
    if not lines:
        return SandboxResult(False, error=f"killed or crashed (exit {p.returncode}): {p.stderr[-500:]}")
    try:
        data = json.loads(lines[-1])
    except ValueError:
        return SandboxResult(False, error=f"unparseable sandbox output: {lines[-1][:200]}")
    return SandboxResult(bool(data["ok"]), data.get("value"), data.get("error", ""))