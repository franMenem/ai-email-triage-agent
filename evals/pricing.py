"""
Price of the models, to cost the eval runs and to stop them at a spending limit.

Standard prices in USD per million tokens (no caching, no batch).
"""

AS_OF = "2026-12-22"
SOURCE = "Anthropic pricing page"

# model: (input, output)
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5-6": (4.0, 20.0),
}


def check_models(*models):
    """Stops before any paid call if a model has no price (None = no judge)."""
    unknown = [m for m in models if m is not None and m not in PRICES]
    if unknown:
        raise SystemExit(
            f"No price for {unknown} in evals/pricing.py (known: {sorted(PRICES)})"
        )


def cost(model, input_tokens, output_tokens):
    """USD of those tokens, or None for a model without a price."""
    if model not in PRICES:
        return None
    price_in, price_out = PRICES[model]
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000
