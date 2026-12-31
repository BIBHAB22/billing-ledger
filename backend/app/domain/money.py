"""Exact money arithmetic.

Rounding rule (also in DESIGN.md):
  1. Every line amount is computed exactly: quantity x unit price, no rounding.
  2. The invoice total is the exact sum rounded once to cents, half-to-even
     (banker's rounding, so ties do not bias totals upward across many invoices).
  3. Line amounts are then allocated by the largest-remainder method: each line
     is floored to cents, and the cents still missing from the total go one at a
     time to the lines with the largest discarded fractions (earlier line wins a
     tie). So the lines always add up to the total, and no line is ever more
     than one cent away from its exact value.
"""
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal, Inexact, InvalidOperation

CENT = Decimal("0.01")

# Used for multiplication and addition. Inexact is trapped: if a result ever
# needed rounding, we raise instead of silently losing a digit.
EXACT = Context(prec=60, traps=[Inexact, InvalidOperation])
# Used only for the explicit rounding steps.
ROUNDING = Context(prec=60, traps=[InvalidOperation])


def mul(a: Decimal, b: Decimal) -> Decimal:
    return EXACT.multiply(a, b)


def add(*xs: Decimal) -> Decimal:
    total = Decimal(0)
    for x in xs:
        total = EXACT.add(total, x)
    return total


def round_total(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_EVEN, context=ROUNDING)


def allocate(exact_amounts: list[Decimal]) -> tuple[list[Decimal], Decimal]:
    """Round each line so that the rounded lines sum exactly to the rounded total."""
    total = round_total(add(*exact_amounts))
    floors = [x.quantize(CENT, rounding=ROUND_FLOOR, context=ROUNDING) for x in exact_amounts]
    missing_cents = int(EXACT.subtract(total, add(*floors)).scaleb(2, context=EXACT))
    # 0 <= missing_cents <= len(lines), proven in tests/test_money.py
    order = sorted(range(len(exact_amounts)),
                   key=lambda i: (-(exact_amounts[i] - floors[i]), i))
    for i in order[:missing_cents]:
        floors[i] = add(floors[i], CENT)
    return floors, total


def money_str(x: Decimal) -> str:
    """Canonical string for hashing and APIs: always two decimals."""
    return str(x.quantize(CENT, context=ROUNDING))
