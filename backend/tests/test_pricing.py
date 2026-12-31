import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import given, settings, strategies as st

from app.domain.pricing import (NoPriceError, PriceVersion, Tier, Usage, latest_revisions,
                                price_lines, rate, resolve_version)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


def pv(id, eff, tiers, recorded=T0):
    return PriceVersion(id, eff, recorded, tuple(Tier(None if u is None else Decimal(u), Decimal(p))
                                                 for u, p in tiers))


BASIC = pv("v1", date(2026, 1, 1), [("100", "1.00"), ("1000", "0.50"), (None, "0.10")])


def reference_cost(q: Decimal, v: PriceVersion) -> Decimal:
    """Independent re-implementation: integrate the tier schedule over [0, q]."""
    cost, lower = Decimal(0), Decimal(0)
    for t in v.tiers:
        upper = q if t.up_to is None else min(q, t.up_to)
        if upper > lower:
            cost += (upper - lower) * t.unit_price
        if t.up_to is None or q <= t.up_to:
            break
        lower = t.up_to
    return cost


quantities = st.decimals(min_value=Decimal("0"), max_value=Decimal("500"), places=3,
                         allow_nan=False, allow_infinity=False)


def make_usage(qs, start=datetime(2026, 3, 1, tzinfo=timezone.utc)):
    return [Usage(f"e{i}", 0, start + timedelta(minutes=i), q) for i, q in enumerate(qs)]


@given(st.lists(quantities, max_size=30))
def test_single_version_matches_reference(qs):
    lines = rate("api", make_usage(qs), [BASIC], NOW)
    total_q = sum(qs, Decimal(0))
    assert sum((l.quantity for l in lines), Decimal(0)) == total_q
    assert sum((l.exact_amount for l in lines), Decimal(0)) == reference_cost(total_q, BASIC)


@given(st.lists(quantities, max_size=30), st.randoms(use_true_random=False))
def test_arrival_order_and_batching_do_not_matter(qs, rnd):
    usage = make_usage(qs)
    shuffled = usage[:]
    rnd.shuffle(shuffled)
    a = [(l.price_version_id, l.tier_index, l.quantity, l.usage) for l in rate("api", usage, [BASIC], NOW)]
    b = [(l.price_version_id, l.tier_index, l.quantity, l.usage) for l in rate("api", shuffled, [BASIC], NOW)]
    assert a == b


@given(st.lists(quantities, min_size=1, max_size=30), st.integers(min_value=0, max_value=29))
@settings(max_examples=200)
def test_mid_period_price_change_keeps_tier_position(qs, change_after):
    v2 = pv("v2", date(2026, 3, 1) + timedelta(days=1),
            [("100", "2.00"), ("1000", "1.00"), (None, "0.20")])  # double price from day 2
    start = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    usage = [Usage(f"e{i}", 0, start + timedelta(days=1 if i >= change_after else 0, minutes=i), q)
             for i, q in enumerate(qs)]
    lines = rate("api", usage, [BASIC, v2], NOW)
    before = sum((u.quantity for u in usage if u.occurred_at.day == 1), Decimal(0))
    total = sum(qs, Decimal(0))
    # cost = v1 schedule on [0, before] + v2 schedule on [before, total]
    expected = reference_cost(before, BASIC) + reference_cost(total, v2) - reference_cost(before, v2)
    assert sum((l.exact_amount for l in lines), Decimal(0)) == expected


@given(st.lists(quantities, max_size=30))
def test_priced_lines_add_up_to_total(qs):
    priced, total = price_lines(rate("api", make_usage(qs), [BASIC], NOW))
    assert sum((p.amount for p in priced), Decimal(0)) == total


def test_batch_crossing_tier_boundary_is_split():
    lines = rate("api", make_usage([Decimal("60"), Decimal("60")]), [BASIC], NOW)
    assert [(l.tier_index, l.quantity) for l in lines] == [(0, Decimal(100)), (1, Decimal(20))]
    assert lines[0].usage[("e1", 0)] == Decimal(40) and lines[1].usage[("e1", 0)] == Decimal(20)


def test_retroactive_change_is_bitemporal():
    later = T0 + timedelta(days=90)
    retro = pv("v1b", date(2026, 1, 1), [(None, "9.00")], recorded=later)
    day = date(2026, 2, 1)
    assert resolve_version([BASIC, retro], day, later - timedelta(seconds=1)).id == "v1"
    assert resolve_version([BASIC, retro], day, later).id == "v1b"
    with pytest.raises(NoPriceError):
        resolve_version([BASIC], date(2025, 12, 31), NOW)


def test_corrections_supersede_earlier_revisions():
    t = datetime(2026, 3, 1, tzinfo=timezone.utc)
    rows = [Usage("a", 0, t, Decimal(5)), Usage("a", 2, t, Decimal(7)), Usage("a", 1, t, Decimal(1)),
            Usage("b", 0, t, Decimal(1))]
    assert sorted((u.event_id, u.revision) for u in latest_revisions(rows)) == [("a", 2), ("b", 0)]


def test_invalid_tiers_rejected():
    with pytest.raises(ValueError):
        pv("x", date(2026, 1, 1), [("100", "1"), ("50", "1"), (None, "1")])
    with pytest.raises(ValueError):
        pv("x", date(2026, 1, 1), [("100", "1")])
