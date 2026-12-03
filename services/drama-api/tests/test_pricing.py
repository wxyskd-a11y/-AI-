"""Pricing table: model aliases, peak windows and USD conversion."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.providers.llm.pricing import (
    DEFAULT_MODEL,
    estimate_cost_cny,
    is_peak,
    normalize_model,
    to_usd,
)

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")


def test_normalize_model_aliases():
    assert normalize_model("deepseek-v4-flash") == "deepseek-flash"
    assert normalize_model("DeepSeek-Chat") == "deepseek-flash"
    assert normalize_model("deepseek-reasoner") == "deepseek-flash"
    assert normalize_model("deepseek-v4-pro") == "deepseek-v4-pro"
    assert normalize_model("deepseek-pro") == "deepseek-v4-pro"
    assert normalize_model(None) == DEFAULT_MODEL
    assert normalize_model("deepseek-unknown-model") == DEFAULT_MODEL


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (8, 59, False),
        (9, 0, True),
        (11, 59, True),
        (12, 0, False),
        (14, 0, True),
        (17, 59, True),
        (18, 0, False),
        (23, 30, False),
    ],
)
def test_is_peak_weekday_boundaries(hour, minute, expected):
    moment = datetime(2026, 12, 2, hour, minute, tzinfo=BEIJING)  # Wednesday
    assert is_peak(moment) is expected


def test_is_peak_is_never_peak_on_weekends():
    saturday = datetime(2026, 12, 5, 10, 0, tzinfo=BEIJING)
    sunday = datetime(2026, 12, 6, 15, 0, tzinfo=BEIJING)
    assert is_peak(saturday) is False
    assert is_peak(sunday) is False


def test_is_peak_treats_naive_datetimes_as_beijing_time():
    assert is_peak(datetime(2026, 12, 2, 10, 0)) is True
    assert is_peak(datetime(2026, 12, 2, 13, 0)) is False


def test_estimate_cost_uses_off_peak_price():
    cost, peak = estimate_cost_cny(
        "deepseek-flash",
        cache_hit_tokens=500_000,
        cache_miss_tokens=500_000,
        completion_tokens=250_000,
        at=datetime(2026, 12, 5, 3, 0, tzinfo=BEIJING),
    )
    # 0.5 * 0.02 + 0.5 * 1.00 + 0.25 * 4.00
    assert cost == Decimal("1.510000")
    assert peak is False


def test_estimate_cost_uses_peak_price():
    cost, peak = estimate_cost_cny(
        "deepseek-flash",
        cache_hit_tokens=500_000,
        cache_miss_tokens=500_000,
        completion_tokens=250_000,
        at=datetime(2026, 12, 2, 10, 0, tzinfo=BEIJING),
    )
    # 0.5 * 0.04 + 0.5 * 2.00 + 0.25 * 8.00
    assert cost == Decimal("3.020000")
    assert peak is True


def test_estimate_cost_for_pro_model():
    cost, _peak = estimate_cost_cny(
        "deepseek-v4-pro",
        cache_hit_tokens=1_000_000,
        cache_miss_tokens=0,
        completion_tokens=0,
        at=datetime(2026, 12, 5, 3, 0, tzinfo=BEIJING),
    )
    assert cost == Decimal("0.150000")


def test_estimate_cost_of_a_realistic_smoke_run():
    cost, _peak = estimate_cost_cny(
        "deepseek-flash",
        cache_hit_tokens=0,
        cache_miss_tokens=8_000,
        completion_tokens=5_000,
        at=datetime(2026, 12, 5, 3, 0, tzinfo=BEIJING),
    )
    assert cost == Decimal("0.028000")


def test_to_usd_uses_configurable_rate():
    assert to_usd(Decimal("7.2")) == Decimal("1.000000")
    assert to_usd(Decimal("3.6"), 7.2) == Decimal("0.500000")
    assert to_usd(Decimal("1"), 7.0) == Decimal("0.142857")
