"""Price energy that follows the OMIE market.

Every indexed tariff here has the same shape, before network access and other
costs that don't depend on the market:

    (OMIE + margin) x (1 + losses)

This module has no Home Assistant dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from functools import cache
from pathlib import Path

from .billing import Index, Period

QUARTER_SECONDS = 15 * 60
# With less than this share of the prices, an average could be far off.
MIN_COVERAGE = 0.9
MARKET_STEP = Decimal("0.00000001")
LOSSES_FOLDER = Path(__file__).parent / "losses"


class MissingLossesError(ValueError):
    """There is no loss profile for a year."""

    def __init__(self, day: date) -> None:
        """Keep the day it was needed for."""
        super().__init__(f"There are no loss profiles for {day.year}")
        self.day = day


@dataclass(frozen=True, kw_only=True)
class MarketPrice:
    """A price in EUR/kWh, and whether some of its data was missing."""

    price: Decimal
    estimated: bool


@dataclass(kw_only=True)
class Market:
    """OMIE prices, grid losses and when energy was used.

    Quarter hours are numbered since 1970, so clock changes don't matter.
    """

    timezone: tzinfo
    # The quarter hour that is going on. Later ones haven't been used yet.
    now: int
    # EUR/kWh in Portugal.
    prices: dict[int, float] = field(default_factory=dict)
    # Share of the energy lost up to a low voltage home, from 1 January.
    losses: Mapping[int, Sequence[float]] = field(default_factory=dict)
    # kWh on each of the meter's counters for each quarter hour of a day.
    usage: dict[date, Mapping[Period, Sequence[float]]] = field(default_factory=dict)

    @property
    def today(self) -> date:
        """Return the current day."""
        return self._day(self.now)

    def quarters(self, day: date) -> range:
        """Return a day's quarter hours, which are 92 or 100 on clock changes."""
        return range(
            _midnight(day, self.timezone),
            _midnight(day + timedelta(days=1), self.timezone),
        )

    def current(self, index: Index) -> Decimal | None:
        """Return the price of the energy used now."""
        price = self._price(self.now, index)
        return None if price is None else _decimal(price)

    def day(self, day: date, counter: Period, index: Index) -> MarketPrice | None:
        """Return the average price of what a counter measured on a day.

        Without details of when it was used, usage is taken as even.
        """
        quarters = [q for q in self.quarters(day) if q <= self.now]
        usage = self.usage.get(day, {}).get(counter, ())
        weights = list(usage[: len(quarters)])
        even = len(weights) < len(quarters) or not any(weights)
        if even:
            weights = [1.0] * len(quarters)
        cost = known = total = 0.0
        for quarter, weight in zip(quarters, weights, strict=True):
            total += weight
            if (price := self._price(quarter, index)) is not None:
                known += weight
                cost += weight * price
        if not known or known < total * MIN_COVERAGE:
            return None
        return MarketPrice(price=_decimal(cost / known), estimated=even)

    def average(self, start: date, end: date, index: Index) -> MarketPrice | None:
        """Return the price from the plain averages over some days."""
        first = self.quarters(start).start
        last = min(self.quarters(end).stop, self.now + 1)
        quarters = range(first, last)
        prices = [self.prices[q] for q in quarters if q in self.prices]
        if not prices or len(prices) < len(quarters) * MIN_COVERAGE:
            return None
        omie = sum(prices) / len(prices)
        losses = sum(self._loss(q, index) for q in quarters) / len(quarters)
        return MarketPrice(
            price=_decimal((omie + float(index.margin)) * (1 + losses)),
            estimated=len(prices) < len(quarters),
        )

    def _price(self, quarter: int, index: Index) -> float | None:
        """Return the price of a quarter hour."""
        if (omie := self.prices.get(quarter)) is None:
            return None
        return (omie + float(index.margin)) * (1 + self._loss(quarter, index))

    def _loss(self, quarter: int, index: Index) -> float:
        """Return the share of energy lost in a quarter hour."""
        if index.losses is not None:
            return float(index.losses)
        day = self._day(quarter)
        if (losses := self.losses.get(day.year)) is None:
            raise MissingLossesError(day)
        return losses[quarter - _midnight(date(day.year, 1, 1), self.timezone)]

    def _day(self, quarter: int) -> date:
        """Return the day a quarter hour belongs to."""
        return datetime.fromtimestamp(quarter * QUARTER_SECONDS, self.timezone).date()


def quarter_of(moment: datetime) -> int:
    """Return the quarter hour a moment belongs to."""
    return int(moment.timestamp()) // QUARTER_SECONDS


def load_losses(year: int) -> list[float] | None:
    """Read a year's loss profile, if this version has it."""
    path = LOSSES_FOLDER / f"{year}.csv"
    if not path.exists():
        return None
    return [
        int(value) / 1_000_000
        for line in path.read_text().splitlines()
        for value in line.split(",")
    ]


@cache
def _midnight(day: date, timezone: tzinfo) -> int:
    """Return the first quarter hour of a day."""
    return quarter_of(datetime.combine(day, time(), timezone))


def _decimal(price: float) -> Decimal:
    """Convert a price without picking up binary digits."""
    return Decimal(price).quantize(MARKET_STEP)
