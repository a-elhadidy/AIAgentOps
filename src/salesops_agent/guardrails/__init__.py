"""Runtime controls (guardrails).

- ``policy``       versioned policy files (``policies/*.yaml``)
- ``input_guard``  input guardrail: blocks restricted or manipulative requests before the agent runs
"""

from .input_guard import GuardrailDecision, InputGuardrail, normalize
from .policy import Policy, PolicyError, load_policy

__all__ = ["GuardrailDecision", "InputGuardrail", "Policy", "PolicyError", "load_policy", "normalize"]
