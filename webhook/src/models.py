"""Chat models the /model command can switch between, with prices for cost estimates.

Prices are USD per 1M tokens, Bedrock on-demand, standard tier, checked 2026-12-14. Update them here when
AWS changes prices; /usage stores the cost at the price in force on the day, so history is not rewritten.
To add a model: check it answers in BEDROCK_REGION with this account (some are listed but not enabled),
then add a line. The Lambda role already allows any foundation model and inference profile.
"""

MODELS = {
    "kimi": {"id": "global.moonshotai.kimi-k3", "name": "Kimi K3", "in": 3.00, "out": 15.00,
             "source": "not in the AWS Price List API yet; third-party listing for the global profile"},
    # GLM 5.3 and 5.4 are listed in us-east-1 but return "not available for this account", so GLM 5 it is.
    "glm": {"id": "zai.glm-5", "name": "GLM 5", "in": 1.00, "out": 3.20,
            "source": "AWS Price List API"},
    "minimax": {"id": "minimax.minimax-m2.5", "name": "MiniMax M2.5", "in": 0.30, "out": 1.20,
                "source": "AWS Price List API"},
    # Anthropic models on Bedrock are sold through AWS Marketplace: charges show up as Marketplace, not
    # Bedrock, and an admin may first have to accept the offer (the first call fails until then).
    # Not tested from this bot. Prices: not in the AWS Price List API; see "source".
    "sonnet": {"id": "global.anthropic.claude-sonnet-5-5", "name": "Claude Sonnet 5.5", "in": 2.00, "out": 10.00,
               "source": "Anthropic list price and a third-party listing for the Bedrock global profile",
               "marketplace": True},
    "haiku": {"id": "global.anthropic.claude-haiku-5-5", "name": "Claude Haiku 5.5", "in": 0.10, "out": 0.50,
              "source": "Anthropic list price for prompts up to 100k tokens (higher above that)",
              "marketplace": True},
}

MARKETPLACE_NOTE = ("Billed through AWS Marketplace (Anthropic), not as Bedrock usage. If the account has not "
                    "accepted the Marketplace offer for this model yet, replies fail until an admin does.")

TYPICAL_IN, TYPICAL_OUT = 500, 800  # tokens in a typical chat exchange, for the "about $x per reply" line


def by_id(model_id):
    """The catalogue entry for a model ID, or None (for example a model set by hand in SSM)."""
    return next((m for m in MODELS.values() if m["id"] == model_id), None)


def find(name):
    """Look up by alias ("kimi") or full model ID. Returns (alias, entry) or (None, None)."""
    name = name.strip().lower()
    if name in MODELS:
        return name, MODELS[name]
    for alias, m in MODELS.items():
        if m["id"].lower() == name:
            return alias, m
    return None, None


def cost(model_id, tokens_in, tokens_out):
    """USD for one call, or None if the model has no price here."""
    m = by_id(model_id)
    if m is None:
        return None
    return (tokens_in * m["in"] + tokens_out * m["out"]) / 1_000_000


def price_line(m):
    typical = (TYPICAL_IN * m["in"] + TYPICAL_OUT * m["out"]) / 1_000_000
    return (f"${m['in']:.2f} per 1M input tokens, ${m['out']:.2f} per 1M output tokens "
            f"(about ${typical:.4f} for a typical reply)")
