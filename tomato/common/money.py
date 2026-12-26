"""Money is whole micro-rupees. 1 rupee = 1,000,000 micro-rupees. No floats are stored.

Handy fact: a price of X rupees per 1M tokens is the same number as X micro-rupees per token.
"""
from decimal import Decimal

from . import settings

MICRO = 1_000_000


def milli_price(usd_per_million: float | Decimal) -> int:
    """Price of one token in thousandths of a micro-rupee, so cheap models do not round to zero."""
    return int((Decimal(str(usd_per_million)) * Decimal(str(settings.USD_INR)) * 1000).to_integral_value())


def cost_micro(in_milli: int, out_milli: int, prompt_tokens: int, completion_tokens: int) -> int:
    """Cost rounded up to a whole micro-rupee."""
    return -(-(prompt_tokens * in_milli + completion_tokens * out_milli) // 1000)


def rupees(micro: int | None) -> float:
    return round((micro or 0) / MICRO, 6)
