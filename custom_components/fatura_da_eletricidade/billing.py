"""Calculate Portuguese electricity bills.

This module has no Home Assistant dependencies.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from itertools import pairwise

ZERO = Decimal(0)
ONE = Decimal(1)
CENT = Decimal("0.01")


class Period(StrEnum):
    """A tariff period that has its own energy price."""

    SIMPLES = "simples"
    VAZIO = "vazio"
    FORA_DE_VAZIO = "fora_de_vazio"
    PONTA = "ponta"
    CHEIAS = "cheias"


class LineKind(StrEnum):
    """What an invoice line charges for."""

    ENERGY = "energy"
    POWER = "power"
    IEC = "iec"
    DGEG = "dgeg"
    CAV = "cav"


@dataclass(frozen=True, kw_only=True)
class TaxRules:
    """Taxes and fees that apply from a given date."""

    valid_from: date
    vat_standard: Decimal
    vat_reduced: Decimal
    # Usage that pays reduced VAT, in kWh per 30 days.
    reduced_kwh: Decimal
    reduced_kwh_large_family: Decimal
    # Highest contracted power, in kVA, at which each reduced rate applies.
    reduced_energy_max_kva: Decimal
    reduced_network_power_max_kva: Decimal
    iec_per_kwh: Decimal
    dgeg_per_month: Decimal
    cav_per_month: Decimal


# Mainland Portugal, oldest first.
TAX_RULES = (
    TaxRules(
        valid_from=date(2025, 1, 1),
        vat_standard=Decimal("0.23"),
        vat_reduced=Decimal("0.06"),
        reduced_kwh=Decimal(200),
        reduced_kwh_large_family=Decimal(300),
        reduced_energy_max_kva=Decimal("6.9"),
        reduced_network_power_max_kva=Decimal("3.45"),
        iec_per_kwh=Decimal("0.001"),
        dgeg_per_month=Decimal("0.07"),
        cav_per_month=Decimal("2.85"),
    ),
)


class IndexKind(StrEnum):
    """How an indexed tariff uses the market's prices."""

    # The plain average over the days billed.
    AVERAGE = "indexed_average"
    # The price of each quarter hour, for what was used during it.
    QUARTER_HOUR = "indexed_quarter_hour"


@dataclass(frozen=True, kw_only=True)
class Index:
    """The part of an energy price that follows the OMIE market."""

    kind: IndexKind
    # Added to the market's price before losses, in EUR/kWh.
    margin: Decimal = ZERO
    # Share of the energy lost in the grid. Empty follows E-REDES' profile.
    losses: Decimal | None = None


@dataclass(frozen=True, kw_only=True)
class Terms:
    """Contract terms, with prices before VAT and before discounts."""

    contracted_kva: Decimal
    # With an index, only what is added to the market's part.
    energy_per_kwh: Mapping[Period, Decimal]
    power_per_day: Decimal
    energy_discount: Decimal = ZERO
    power_discount: Decimal = ZERO
    # The regulated network access part of power_per_day. Only needed when the
    # contracted power is low enough for that part to pay reduced VAT.
    network_power_per_day: Decimal | None = None
    index: Index | None = None


@dataclass(frozen=True, kw_only=True)
class Segment:
    """Usage over consecutive days, both ends included, under the same terms."""

    start: date
    end: date
    kwh: Mapping[Period, Decimal]
    terms: Terms

    def __post_init__(self) -> None:
        """Reject segments that can't be billed."""
        if self.end < self.start:
            raise ValueError("A segment can't end before it starts")
        if self.kwh.keys() != self.terms.energy_per_kwh.keys():
            raise ValueError("Usage and prices must cover the same tariff periods")
        if any(kwh < 0 for kwh in self.kwh.values()):
            raise ValueError("Usage can't be negative")

    @property
    def days(self) -> int:
        """Return the number of days billed."""
        return (self.end - self.start).days + 1


@dataclass(frozen=True, kw_only=True)
class Fees:
    """Monthly fees on a bill, which suppliers prorate in different ways."""

    # One entry per invoice line: Galp, for example, bills each month separately.
    cav_months: Sequence[Decimal] = (ONE,)
    dgeg_months: Decimal = ONE
    # EDP bills the CAV as an invoice of its own, so its VAT is rounded separately.
    cav_on_own_invoice: bool = False


@dataclass(frozen=True, kw_only=True)
class Line:
    """An invoice line."""

    kind: LineKind
    start: date
    end: date
    quantity: Decimal
    unit_price: Decimal
    net: Decimal
    vat_rate: Decimal
    period: Period | None = None
    own_invoice: bool = False


@dataclass(frozen=True)
class Bill:
    """A calculated bill."""

    lines: tuple[Line, ...]

    @property
    def net(self) -> Decimal:
        """Return the amount before VAT."""
        return sum((line.net for line in self.lines), ZERO)

    @property
    def vat(self) -> Decimal:
        """Return the VAT, rounded once per invoice and rate."""
        bases: defaultdict[tuple[bool, Decimal], Decimal] = defaultdict(Decimal)
        for line in self.lines:
            bases[line.own_invoice, line.vat_rate] += line.net
        return sum((_round(base * rate) for (_, rate), base in bases.items()), ZERO)

    @property
    def total(self) -> Decimal:
        """Return the amount to pay."""
        return self.net + self.vat

    @property
    def kwh(self) -> Decimal:
        """Return the usage billed."""
        return sum(
            (line.quantity for line in self.lines if line.kind is LineKind.ENERGY),
            ZERO,
        )

    def net_of(self, *kinds: LineKind) -> Decimal:
        """Return the amount before VAT of some kinds of line."""
        return sum((line.net for line in self.lines if line.kind in kinds), ZERO)


def tax_rules_on(day: date) -> TaxRules:
    """Return the tax rules in force on a day."""
    for rules in reversed(TAX_RULES):
        if rules.valid_from <= day:
            return rules
    raise ValueError(f"No tax rules for {day}")


def reduced_vat_kwh(
    days: int,
    contracted_kva: Decimal,
    rules: TaxRules,
    *,
    large_family: bool,
    whole_kwh: bool,
) -> Decimal:
    """Return how much usage pays reduced VAT over some days."""
    if contracted_kva > rules.reduced_energy_max_kva:
        return ZERO
    per_30_days = rules.reduced_kwh_large_family if large_family else rules.reduced_kwh
    limit = _round(per_30_days * days / 30)
    return _round(limit, ONE) if whole_kwh else limit


def power_price(terms: Terms, rules: TaxRules) -> Decimal:
    """Return what a day of contracted power costs, with VAT and discounts."""
    net = terms.power_per_day * (1 - terms.power_discount)
    network = _reduced_vat_power(terms, rules)
    # Discounts come out of the supplier's part, as the network part is regulated.
    reduced = ZERO if network is None else min(network, net)
    return reduced * (1 + rules.vat_reduced) + (net - reduced) * (
        1 + rules.vat_standard
    )


def calculate_bill(
    segments: Sequence[Segment],
    *,
    fees: Fees | None = None,
    large_family: bool = False,
    whole_kwh_limit: bool = True,
) -> Bill:
    """Calculate one supplier's bill.

    Segments must be in order and leave no days out. Suppliers may round the
    reduced VAT limit to whole kWh, which whole_kwh_limit controls.
    """
    if not segments:
        raise ValueError("A bill needs at least one segment")
    for previous, current in pairwise(segments):
        if current.start != previous.end + timedelta(days=1):
            raise ValueError("Segments must be consecutive")
    if any(segment.terms.index is not None for segment in segments):
        raise ValueError("Indexed prices must be worked out first")

    lines: list[Line] = []
    for segment in segments:
        rules = tax_rules_on(segment.start)
        lines += _energy_lines(segment, rules, large_family, whole_kwh_limit)
        lines += _power_lines(segment, rules)
    lines += _tax_lines(segments, fees or Fees())
    return Bill(tuple(lines))


def _energy_lines(
    segment: Segment, rules: TaxRules, large_family: bool, whole_kwh_limit: bool
) -> list[Line]:
    """Split each period's usage between the reduced and standard VAT rates."""
    limit = reduced_vat_kwh(
        segment.days,
        segment.terms.contracted_kva,
        rules,
        large_family=large_family,
        whole_kwh=whole_kwh_limit,
    )
    total = sum(segment.kwh.values(), ZERO)
    lines = []
    for period, kwh in segment.kwh.items():
        reduced = kwh
        if total > limit:
            reduced = _round(limit * kwh / total, ONE if whole_kwh_limit else CENT)
            reduced = min(reduced, kwh)
        for quantity, vat_rate in (
            (reduced, rules.vat_reduced),
            (kwh - reduced, rules.vat_standard),
        ):
            if quantity:
                price = segment.terms.energy_per_kwh[period]
                lines.append(
                    Line(
                        kind=LineKind.ENERGY,
                        start=segment.start,
                        end=segment.end,
                        quantity=quantity,
                        unit_price=price,
                        net=_net(quantity, price, segment.terms.energy_discount),
                        vat_rate=vat_rate,
                        period=period,
                    )
                )
    return lines


def _reduced_vat_power(terms: Terms, rules: TaxRules) -> Decimal | None:
    """Return the part of the daily power price that pays reduced VAT, if any."""
    if terms.contracted_kva > rules.reduced_network_power_max_kva:
        return None
    if terms.network_power_per_day is None:
        raise ValueError(
            "The network access price is needed up to "
            f"{rules.reduced_network_power_max_kva} kVA"
        )
    return terms.network_power_per_day


def _power_lines(segment: Segment, rules: TaxRules) -> list[Line]:
    """Charge contracted power, splitting out the network part when VAT differs."""
    terms = segment.terms
    days = Decimal(segment.days)
    net = _net(days, terms.power_per_day, terms.power_discount)

    def line(unit_price: Decimal, amount: Decimal, vat_rate: Decimal) -> Line:
        return Line(
            kind=LineKind.POWER,
            start=segment.start,
            end=segment.end,
            quantity=days,
            unit_price=unit_price,
            net=amount,
            vat_rate=vat_rate,
        )

    network_price = _reduced_vat_power(terms, rules)
    if network_price is None:
        return [line(terms.power_per_day, net, rules.vat_standard)]
    # Discounts come out of the supplier's part, as the network part is regulated.
    network = min(_net(days, network_price), net)
    supplier_price = terms.power_per_day - network_price
    return [
        line(network_price, network, rules.vat_reduced),
        line(supplier_price, net - network, rules.vat_standard),
    ]


def _tax_lines(segments: Sequence[Segment], fees: Fees) -> list[Line]:
    """Charge the taxes and fees that apply to the bill as a whole."""
    start, end = segments[0].start, segments[-1].end
    rules = tax_rules_on(end)
    kwh = sum((sum(segment.kwh.values(), ZERO) for segment in segments), ZERO)

    charges = [
        (LineKind.IEC, kwh, rules.iec_per_kwh, rules.vat_standard),
        (LineKind.DGEG, fees.dgeg_months, rules.dgeg_per_month, rules.vat_standard),
    ]
    charges += [
        (LineKind.CAV, months, rules.cav_per_month, rules.vat_reduced)
        for months in fees.cav_months
    ]
    return [
        Line(
            kind=kind,
            start=start,
            end=end,
            quantity=quantity,
            unit_price=price,
            net=_net(quantity, price),
            vat_rate=vat_rate,
            own_invoice=kind is LineKind.CAV and fees.cav_on_own_invoice,
        )
        for kind, quantity, price, vat_rate in charges
        if quantity
    ]


def _net(quantity: Decimal, price: Decimal, discount: Decimal = ZERO) -> Decimal:
    """Return a line's amount, rounding the value and the discount like invoices do."""
    value = _round(quantity * price)
    return value - _round(value * discount)


def _round(value: Decimal, step: Decimal = CENT) -> Decimal:
    """Round half up."""
    return value.quantize(step, ROUND_HALF_UP)
