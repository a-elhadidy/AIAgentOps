"""Sandbox executor: validate analysis code, then run it in an isolated child process.

Layers, in order:
  1. static AST validation in this process (validator.py); rejected code never runs;
  2. a separate interpreter: ``python -I -S -B``, an empty environment (no API keys),
     a throwaway working directory, a wall-clock timeout, and memory and CPU limits
     where the OS supports them (POSIX);
  3. a PEP 578 audit hook inside the child that aborts file, network, process and
     import activity (_runner.py);
  4. controlled input (only approved CRM collections, with contact emails removed)
     and controlled output (one JSON object, size-capped).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .validator import SandboxViolation, validate

RUNNER = Path(__file__).with_name("_runner.py")


@dataclass(frozen=True)
class SandboxLimits:
    timeout_s: float = 5.0
    max_output_chars: int = 20_000
    max_stdout_chars: int = 4_000
    max_range: int = 100_000
    memory_mb: int = 512  # POSIX only


def run_analysis(code: str, data: dict[str, list[dict[str, Any]]], *, today: date,
                 limits: SandboxLimits = SandboxLimits()) -> dict[str, Any]:
    """Run analysis code over ``data``. Always returns a JSON-able dict with a ``status`` field."""
    t0 = time.perf_counter()
    try:
        validate(code)
    except SandboxViolation as exc:
        return _error("validation", str(exc), t0)

    request = json.dumps({
        "code": code,
        "data": data,
        "today": today.isoformat(),
        "limits": {"max_output_chars": limits.max_output_chars, "max_stdout_chars": limits.max_stdout_chars,
                   "max_range": limits.max_range},
    })
    env = {"PYTHONIOENCODING": "utf-8"}
    if os.name == "nt" and "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]  # required for the interpreter to start on Windows

    with tempfile.TemporaryDirectory(prefix="salesops-sandbox-") as workdir:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-S", "-B", str(RUNNER)],
                input=request, capture_output=True, text=True, encoding="utf-8",
                timeout=limits.timeout_s, env=env, cwd=workdir,
                preexec_fn=_posix_limits(limits) if os.name == "posix" else None,
            )
        except subprocess.TimeoutExpired:
            return _error("timeout", f"analysis exceeded the {limits.timeout_s:g} s time limit and was stopped", t0)

    try:
        response = json.loads(proc.stdout)
    except ValueError:
        detail = (proc.stderr or "no output").strip().splitlines()[-1:] or ["no output"]
        return _error("runtime", f"sandbox process failed (exit {proc.returncode}): {detail[0][:300]}", t0)
    response["duration_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return response


def _error(kind: str, message: str, t0: float) -> dict[str, Any]:
    return {"status": "error", "error_type": kind, "message": message,
            "duration_ms": round((time.perf_counter() - t0) * 1000, 1)}


def _posix_limits(limits: SandboxLimits):
    def apply() -> None:  # runs in the child before exec, POSIX only
        import resource
        mem = limits.memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        cpu = int(limits.timeout_s) + 1
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_NOFILE, (16, 16))
    return apply
