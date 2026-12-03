"""DeepSeek price list and peak-hour detection.

Prices come from the official pricing page (captured in docs/spec.md) and are
quoted in CNY per million tokens for the *idle* and *peak* windows.  Peak hours
are Beijing time, Monday-Friday, 09:00-12:00 and 14:00-18:00; everything else
(including weekends and public holidays) bills at the idle rate.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")

#: model -> {token class: (idle_cny_per_mtok, peak_cny_per_mtok)}
PRICE_TABLE: dict[str, dict[str, tuple[Decimal, Decimal]]] = {
    "deepseek-flash": {
        "cache_hit": (Decimal("0.02"), Decimal("0.04")),
        "cache_miss": (Decimal("1.00"), Decimal("2.00")),
        "output": (Decimal("4.00"), Decimal("8.00")),
    },
    "deepseek-v4-pro": {
        "cache_hit": (Decimal("0.15"), Decimal("0.30")),
        "cache_miss": (Decimal("4.50"), Decimal("9.00")),
        "output": (Decimal("13.50"), Decimal("27.00")),
    },
}

DEFAULT_MODEL = "deepseek-flash"

_MODEL_ALIASES = {
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-chat": "deepseek-flash",
    "deepseek-reasoner": "deepseek-flash",
    "deepseek": "deepseek-flash",
    "flash": "deepseek-flash",
    "v4-pro": "deepseek-v4-pro",
    "deepseek-pro": "deepseek-v4-pro",
    "deepseek-v4": "deepseek-v4-pro",
}


def normalize_model(model: str | None) -> str:
    """Map an alias or an unrecognised ``deepseek-*`` name onto a priced model."""
    if not model:
        return DEFAULT_MODEL
    key = model.strip().lower()
    if key in PRICE_TABLE:
        return key
    if key in _MODEL_ALIASES:
        return _MODEL_ALIASES[key]
    if key.startswith("deepseek"):
        return DEFAULT_MODEL
    return DEFAULT_MODEL


def _beijing(at: datetime | None) -> datetime:
    if at is None:
        return datetime.now(BEIJING)
    if at.tzinfo is None:
        return at.replace(tzinfo=BEIJING)
    return at.astimezone(BEIJING)


_PEAK_WINDOWS = ((time(9, 0), time(12, 0)), (time(14, 0), time(18, 0)))


def is_peak(at: datetime | None = None) -> bool:
    """True when ``at`` (default: now) falls in a DeepSeek peak window."""
    local = _beijing(at)
    if local.weekday() >= 5:  # Saturday / Sunday
        return False
    clock = local.time()
    return any(start <= clock < end for start, end in _PEAK_WINDOWS)


def estimate_cost_cny(
    model: str | None,
    *,
    cache_hit_tokens: int = 0,
    cache_miss_tokens: int = 0,
    completion_tokens: int = 0,
    at: datetime | None = None,
) -> tuple[Decimal, bool]:
    """Return ``(cost_in_cny, peak)`` for one call."""
    prices = PRICE_TABLE[normalize_model(model)]
    peak = is_peak(at)
    index = 1 if peak else 0
    million = Decimal(1_000_000)
    cost = (
        prices["cache_hit"][index] * Decimal(int(cache_hit_tokens))
        + prices["cache_miss"][index] * Decimal(int(cache_miss_tokens))
        + prices["output"][index] * Decimal(int(completion_tokens))
    ) / million
    return cost.quantize(Decimal("0.000001")), peak


def to_usd(cost_cny: Decimal | float, usd_cny_rate: float | Decimal = 7.2) -> Decimal:
    """Convert CNY to USD for the ``llm_calls.cost_estimate`` column."""
    rate = Decimal(str(usd_cny_rate))
    if rate <= 0:
        rate = Decimal("7.2")
    return (Decimal(str(cost_cny)) / rate).quantize(Decimal("0.000001"))
