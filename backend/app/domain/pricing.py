"""Tiered, effective-dated, bitemporal pricing. Pure functions, no I/O.

Decisions (recorded in DECISIONS.md):
  * Tiers are graduated and cumulative over the billing period per customer
    and meter: the first `up_to` units are charged at tier 0's price, and so on.
  * Usage is consumed in a fixed order: (occurred_at, event_id). That makes the
    result independent of arrival order and batch boundaries, so a batch that
    crosses a tier boundary is simply split between two tiers.
  * Each unit is charged at the price version effective on its own occurrence
    date (UTC). The tier position keeps counting across a mid-period price
    change: the new version's tiers apply to the cumulative quantity.
  * Price versions are bitemporal. "Which price applied on day D, as we knew it
    at time T": among versions recorded at or before T with
    effective_from <= D, take the latest effective_from; among those, the
    latest recorded. A retroactive change is a new version recorded later.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal

from .money import add, allocate, mul


@dataclass(frozen=True)
class Tier:
    up_to: Decimal | None   # cumulative upper bound; None = unbounded (last tier)
    unit_price: Decimal


@dataclass(frozen=True)
class PriceVersion:
    id: str
    effective_from: date
    recorded_at: datetime
    tiers: tuple[Tier, ...]

    def __post_init__(self) -> None:
        if not self.tiers:
            raise ValueError("price version needs at least one tier")
        bounds = [t.up_to for t in self.tiers]
        if bounds[-1] is not None or any(b is None for b in bounds[:-1]):
            raise ValueError("only the last tier may be unbounded, and it must be")
        finite = [b for b in bounds if b is not None]
        if finite != sorted(set(finite)) or (finite and finite[0] <= 0):
            raise ValueError("tier bounds must be positive and strictly increasing")
        if any(t.unit_price < 0 for t in self.tiers):
            raise ValueError("unit prices cannot be negative")


@dataclass(frozen=True)
class Usage:
    event_id: str
    revision: int
    occurred_at: datetime
    quantity: Decimal


@dataclass
class Line:
    meter: str
    price_version_id: str
    tier_index: int
    unit_price: Decimal
    quantity: Decimal = Decimal(0)
    usage: dict[tuple[str, int], Decimal] = field(default_factory=dict)  # (event_id, revision) -> qty

    @property
    def exact_amount(self) -> Decimal:
        return mul(self.quantity, self.unit_price)


class NoPriceError(LookupError):
    pass


def resolve_version(versions: list[PriceVersion], day: date, as_of: datetime) -> PriceVersion:
    known = [v for v in versions if v.recorded_at <= as_of and v.effective_from <= day]
    if not known:
        raise NoPriceError(f"no price effective on {day} as known at {as_of.isoformat()}")
    return max(known, key=lambda v: (v.effective_from, v.recorded_at, v.id))


def rate(meter: str, usage: list[Usage], versions: list[PriceVersion], as_of: datetime) -> list[Line]:
    """Split usage into lines, one per (price version, tier) actually used."""
    lines: OrderedDict[tuple[str, int], Line] = OrderedDict()
    consumed = Decimal(0)
    for u in sorted(usage, key=lambda u: (u.occurred_at, u.event_id, u.revision)):
        remaining = u.quantity
        if remaining <= 0:
            continue
        v = resolve_version(versions, u.occurred_at.astimezone(timezone.utc).date(), as_of)
        while remaining > 0:
            idx = next(i for i, t in enumerate(v.tiers) if t.up_to is None or consumed < t.up_to)
            tier = v.tiers[idx]
            take = remaining if tier.up_to is None else min(remaining, tier.up_to - consumed)
            line = lines.get((v.id, idx))
            if line is None:
                line = lines[(v.id, idx)] = Line(meter, v.id, idx, tier.unit_price)
            line.quantity = add(line.quantity, take)
            key = (u.event_id, u.revision)
            line.usage[key] = add(line.usage.get(key, Decimal(0)), take)
            consumed = add(consumed, take)
            remaining = add(remaining, -take)
    by_effective = {v.id: v.effective_from for v in versions}
    return sorted(lines.values(), key=lambda l: (l.meter, by_effective[l.price_version_id], l.tier_index))


@dataclass(frozen=True)
class PricedLine:
    line: Line
    amount: Decimal


def price_lines(lines: list[Line]) -> tuple[list[PricedLine], Decimal]:
    amounts, total = allocate([l.exact_amount for l in lines])
    return [PricedLine(l, a) for l, a in zip(lines, amounts)], total


def latest_revisions(rows: list[Usage]) -> list[Usage]:
    """A correction supersedes earlier revisions of the same event."""
    best: dict[str, Usage] = {}
    for r in rows:
        cur = best.get(r.event_id)
        if cur is None or r.revision > cur.revision:
            best[r.event_id] = r
    return list(best.values())
