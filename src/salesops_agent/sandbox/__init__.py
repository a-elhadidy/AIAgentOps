"""Sandboxed analysis over approved CRM data (see the README's "Sandboxed Execution" section).

- ``validator``  layer 1: static AST validation, before anything runs
- ``_runner``    layers 2-3: the isolated child process and its audit hook
- ``executor``   orchestration: validation, isolated execution, timeout, controlled input and output
"""

from .executor import SandboxLimits, run_analysis
from .validator import SandboxViolation, validate

__all__ = ["SandboxLimits", "SandboxViolation", "run_analysis", "validate"]
