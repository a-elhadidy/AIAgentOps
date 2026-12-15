"""Runtime controls (guardrails).

- ``policy``       versioned policy files (``policies/*.yaml``)
- ``input_guard``  input guardrail: blocks restricted or manipulative requests before the agent runs
- ``tool_guard``   tool/action guardrail: agent middleware that checks every tool call before it executes
- ``output_guard`` output guardrail: blocks restricted answers, holds unsafe email drafts for review
- ``hitl``         human-in-the-loop approval gate for high-risk actions (send_email)
"""

from .hitl import APPROVAL_MODES, ApprovalRequest, consume_grant, request_approval
from .input_guard import GuardrailDecision, InputGuardrail, normalize
from .output_guard import OutputGuardrail
from .policy import Policy, PolicyError, load_policy
from .tool_guard import RunContext, ToolGuardrail, ToolGuardrailMiddleware

__all__ = ["APPROVAL_MODES", "ApprovalRequest", "consume_grant", "request_approval", "GuardrailDecision", "InputGuardrail", "OutputGuardrail", "Policy", "PolicyError", "RunContext", "ToolGuardrail",
           "ToolGuardrailMiddleware", "load_policy", "normalize"]
