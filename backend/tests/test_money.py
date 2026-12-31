from decimal import Decimal

from hypothesis import given, strategies as st

from app.domain.money import CENT, allocate, round_total

exact_amounts = st.lists(
    st.decimals(min_value=Decimal("-1000000"), max_value=Decimal("1000000"), places=12,
                allow_nan=False, allow_infinity=False),
    min_size=0, max_size=40)


@given(exact_amounts)
def test_lines_always_sum_to_total(xs):
    lines, total = allocate(xs)
    assert sum(lines, Decimal(0)) == total


@given(exact_amounts)
def test_total_is_exact_sum_rounded_once(xs):
    _, total = allocate(xs)
    assert total == round_total(sum(xs, Decimal(0)))


@given(exact_amounts)
def test_each_line_within_one_cent_and_in_cents(xs):
    lines, _ = allocate(xs)
    for exact, rounded in zip(xs, lines):
        assert abs(rounded - exact) < CENT
        assert rounded == rounded.quantize(CENT)


@given(exact_amounts)
def test_allocation_is_deterministic(xs):
    assert allocate(list(xs)) == allocate(list(xs))


def test_half_to_even_and_known_example():
    # three lines of 1/3 cent-ish values: 0.333.. each, total 1.00
    lines, total = allocate([Decimal("0.3333333"), Decimal("0.3333333"), Decimal("0.3333334")])
    assert total == Decimal("1.00")
    assert lines == [Decimal("0.33"), Decimal("0.33"), Decimal("0.34")]
    assert round_total(Decimal("0.125")) == Decimal("0.12")
    assert round_total(Decimal("0.135")) == Decimal("0.14")
