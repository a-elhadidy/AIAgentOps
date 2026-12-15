"""Token-based cost estimation from configured per-model pricing."""

from __future__ import annotations

from ..config import Settings


def estimate_cost_usd(settings: Settings, input_tokens: int, output_tokens: int, model: str | None = None) -> float | None:
    """Estimated USD cost, or ``None`` if the model has no pricing in config."""
    pricing = settings.pricing.get(model or settings.agent.model)
    if pricing is None:
        return None
    cost = input_tokens / 1_000_000 * pricing.input_per_million + output_tokens / 1_000_000 * pricing.output_per_million
    return round(cost, 8)
