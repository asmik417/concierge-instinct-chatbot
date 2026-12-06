"""Rough cost estimate per Claude call, stored in agent_runs.cost_usd.

Prices are US dollars per 1 million tokens (Anthropic API list prices, Nov 2026).
Cache writes (5-minute TTL) cost 1.25 x the input price. Cache reads have their
own price per model. These are ESTIMATES for monitoring, not billing.
Check https://www.anthropic.com/pricing when prices change.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPrice:
    input: float
    output: float
    cache_read: float

    @property
    def cache_write(self) -> float:
        return self.input * 1.25


PRICES: dict[str, ModelPrice] = {
    "claude-opus-5-5": ModelPrice(input=4.00, output=20.00, cache_read=0.20),
    "claude-sonnet-5-5": ModelPrice(input=2.00, output=10.00, cache_read=0.10),
    # Haiku 5.5: $0.10 / $0.50 for prompts up to 100K tokens (we never come close).
    # Cache-read price not confirmed; assumed 0.1 x input (the design notes).
    "claude-haiku-5-5": ModelPrice(input=0.10, output=0.50, cache_read=0.01),
}


def cost_usd(model: str, usage: dict) -> float | None:
    """Estimated cost of one call, or None if the model isn't in the table."""
    price = PRICES.get(model)
    if price is None:
        return None
    per_token = 1 / 1_000_000
    total = (
        usage.get("input_tokens", 0) * price.input
        + usage.get("output_tokens", 0) * price.output
        + usage.get("cache_creation_input_tokens", 0) * price.cache_write
        + usage.get("cache_read_input_tokens", 0) * price.cache_read
    ) * per_token
    return round(total, 6)
