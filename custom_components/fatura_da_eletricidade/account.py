"""Work out bills from contracts, meter readings and invoice details.

Nothing calculated is stored: every bill is worked out again from this data, so
correcting a price, a reading or a date also corrects the bills it affects.

This module has no Home Assistant dependencies.
"""

from __future__ import annotations

from bisect import bisect_left
from calendar import monthrange
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise

from .billing import (
    CENT,
    ONE,
    TAX_RULES,
    ZERO,
    Bill,
    Fees,
    Period,
    Segment,
    Terms,
    calculate_bill,
    tax_rules_on,
)

ONE_DAY = timedelta(days=1)
# A closing day sooner than this belongs to the next month's bill.
MIN_EXPECTED_DAYS = 15
# A bill with fewer days than the shortest month is a partial one.
FULL_BILL_DAYS = 28
# Invoices use whole kWh, so they can be slightly ahead of the meter's counters.
READING_TOLERANCE = ONE
KWH_STEP = Decimal("0.001")

type Counters = Mapping[Period, Decimal]


class FeeRule(StrEnum):
    """How many months of a monthly fee a supplier puts on a bill."""

    PER_BILL = "per_bill"
    SKIP_PARTIAL_FIRST_BILL = "skip_partial_first_bill"
    BY_DAY = "by_day"


@dataclass(frozen=True, kw_only=True)
class DatedTerms:
    """Contract terms that apply from a day until the next ones."""

    valid_from: date
    terms: Terms
    # Last day of the discounts. They don't expire when this is empty.
    discount_until: date | None = None


@dataclass(frozen=True, kw_only=True)
class Contract:
    """A contract with a supplier. It ends when the next one starts."""

    supplier: str
    start: date
    # Day of the month on which bills are expected to close.
    closing_day: int
    terms: Sequence[DatedTerms]
    cav_rule: FeeRule = FeeRule.PER_BILL
    dgeg_rule: FeeRule = FeeRule.PER_BILL
    cav_on_own_invoice: bool = False
    whole_kwh_limit: bool = True

    def __post_init__(self) -> None:
        """Reject contracts that leave days without a price."""
        if not 1 <= self.closing_day <= 31:
            raise ValueError("The closing day must be between 1 and 31")
        days = sorted(dated.valid_from for dated in self.terms)
        if not days or days[0] > self.start:
            raise ValueError("A contract needs prices from its first day")
        if len(set(days)) != len(days):
            raise ValueError("Only one set of prices can start on each day")

    def terms_on(self, day: date) -> Terms:
        """Return the terms in force on a day of the contract."""
        dated = max(
            (dated for dated in self.terms if dated.valid_from <= day),
            key=lambda dated: dated.valid_from,
        )
        if dated.discount_until is not None and day > dated.discount_until:
            return replace(dated.terms, energy_discount=ZERO, power_discount=ZERO)
        return dated.terms

    def changes(self) -> set[date]:
        """Return the days on which the terms may start to differ."""
        return {dated.valid_from for dated in self.terms} | {
            dated.discount_until + ONE_DAY
            for dated in self.terms
            if dated.discount_until is not None
        }


@dataclass(frozen=True, kw_only=True)
class Invoice:
    """What a received invoice says, which replaces the estimates for its days."""

    start: date
    end: date
    # The meter's counters at the end of the last day.
    counters: Counters | None = None
    fees: Fees | None = None
    total: Decimal | None = None

    def __post_init__(self) -> None:
        """Reject impossible dates."""
        if self.end < self.start:
            raise ValueError("An invoice can't end before it starts")


@dataclass(frozen=True, kw_only=True)
class AccountBill:
    """A bill and how it was worked out."""

    contract: Contract
    start: date
    # Last day of the billing period, which may still be ahead.
    end: date
    # Last day included in the calculation.
    through: date
    bill: Bill
    # Whether usage had to be spread between readings to split or close the bill.
    estimated: bool
    invoice: Invoice | None

    @property
    def is_open(self) -> bool:
        """Return whether there are days left to bill."""
        return self.through < self.end

    @property
    def difference(self) -> Decimal | None:
        """Return how far the calculation is from the invoice's total."""
        if self.invoice is None or self.invoice.total is None or self.is_open:
            return None
        return self.bill.total - self.invoice.total


class Account:
    """Everything known about the electricity supplied to a home."""

    def __init__(
        self,
        *,
        contracts: Sequence[Contract],
        readings: Mapping[date, Counters],
        invoices: Sequence[Invoice] = (),
        large_family: bool = False,
    ) -> None:
        """Set up the account.

        Readings are the meter's counters at the end of each day. The counters on
        an invoice take precedence, as those are the ones that were billed.
        """
        self._contracts = sorted(contracts, key=lambda contract: contract.start)
        self._invoices = sorted(invoices, key=lambda invoice: invoice.start)
        self._large_family = large_family
        self._readings = dict(readings) | {
            invoice.end: invoice.counters
            for invoice in invoices
            if invoice.counters is not None
        }
        self._reading_days = sorted(self._readings)
        self._validate()

    def _validate(self) -> None:
        """Reject data that would bill days twice or with the wrong contract."""
        for contract, following in pairwise(self._contracts):
            if contract.start == following.start:
                raise ValueError("Only one contract can start on each day")
        for invoice, following in pairwise(self._invoices):
            if following.start <= invoice.end:
                raise ValueError("Invoices can't overlap")
        for invoice in self._invoices:
            if not any(
                contract.start <= invoice.start and (end is None or invoice.end <= end)
                for contract, end in self._contract_periods()
            ):
                raise ValueError("An invoice must belong to a single contract")
        if len({frozenset(counters) for counters in self._readings.values()}) > 1:
            raise ValueError("All readings must have the same counters")
        for day, following in pairwise(self._reading_days):
            self._used(self._readings[day], self._readings[following], following)

    def bills(self) -> list[AccountBill]:
        """Return every bill the readings cover, oldest first.

        Bills that started before the first reading are left out, because their
        usage isn't known, and so are those from before the first tax rules.
        """
        if not self._reading_days:
            return []
        first, last = self._reading_days[0] + ONE_DAY, self._reading_days[-1]
        first = max(first, TAX_RULES[0].valid_from)
        return [
            self._bill(contract, start, min(end, last), end, invoice)
            for contract, start, end, invoice in self._billing_periods(last)
            if start >= first
        ]

    def _contract_periods(self) -> Iterator[tuple[Contract, date | None]]:
        """Yield each contract with its last day, if it has ended."""
        for contract, following in pairwise(self._contracts):
            yield contract, following.start - ONE_DAY
        if self._contracts:
            yield self._contracts[-1], None

    def _billing_periods(
        self, last: date
    ) -> Iterator[tuple[Contract, date, date, Invoice | None]]:
        """Yield the periods starting up to a day, from invoices where known."""
        for contract, contract_end in self._contract_periods():
            start = contract.start
            while start <= last and (contract_end is None or start <= contract_end):
                invoice = next((i for i in self._invoices if i.start >= start), None)
                if invoice is not None and invoice.start == start:
                    end = invoice.end
                else:
                    end = _expected_end(start, contract.closing_day)
                    if invoice is not None:
                        end = min(end, invoice.start - ONE_DAY)
                        invoice = None
                    if contract_end is not None:
                        end = min(end, contract_end)
                yield contract, start, end, invoice
                start = end + ONE_DAY

    def _bill(
        self,
        contract: Contract,
        start: date,
        through: date,
        end: date,
        invoice: Invoice | None,
    ) -> AccountBill:
        """Calculate the bill for some of a contract's days."""
        changes = contract.changes() | {rules.valid_from for rules in TAX_RULES}
        splits = sorted(
            day
            for day in changes
            if start < day <= through
            and (
                contract.terms_on(day) != contract.terms_on(day - ONE_DAY)
                or tax_rules_on(day) != tax_rules_on(day - ONE_DAY)
            )
        )
        starts = [start, *splits]
        ends = [*(day - ONE_DAY for day in splits), through]

        segments = []
        for segment_start, segment_end in zip(starts, ends, strict=True):
            terms = contract.terms_on(segment_start)
            used = self._used(
                self._counters_on(segment_start - ONE_DAY),
                self._counters_on(segment_end),
                segment_end,
            )
            segments.append(
                Segment(
                    start=segment_start,
                    end=segment_end,
                    kwh=_usage_by_period(used, terms.energy_per_kwh),
                    terms=terms,
                )
            )

        fees = invoice.fees if invoice is not None else None
        return AccountBill(
            contract=contract,
            start=start,
            end=end,
            through=through,
            bill=calculate_bill(
                segments,
                fees=fees or _expected_fees(contract, start, end),
                large_family=self._large_family,
                whole_kwh_limit=contract.whole_kwh_limit,
            ),
            estimated=any(
                day not in self._readings for day in (start - ONE_DAY, *ends)
            ),
            invoice=invoice,
        )

    def _counters_on(self, day: date) -> Counters:
        """Return the counters at the end of a day, spreading usage if needed."""
        if day in self._readings:
            return self._readings[day]
        index = bisect_left(self._reading_days, day)
        before, after = self._reading_days[index - 1], self._reading_days[index]
        older, newer = self._readings[before], self._readings[after]
        elapsed, gap = (day - before).days, (after - before).days
        return {
            period: older[period]
            + ((newer[period] - older[period]) * elapsed / gap).quantize(KWH_STEP)
            for period in older
        }

    @staticmethod
    def _used(older: Counters, newer: Counters, day: date) -> Counters:
        """Return the usage between two readings."""
        used = {period: newer[period] - older[period] for period in older}
        if any(kwh < -READING_TOLERANCE for kwh in used.values()):
            raise ValueError(f"The meter's counters went down by {day}")
        return {period: max(kwh, ZERO) for period, kwh in used.items()}


def _expected_end(start: date, closing_day: int) -> date:
    """Return the day on which a bill is expected to close."""
    year, month = start.year, start.month
    while True:
        end = date(year, month, min(closing_day, monthrange(year, month)[1]))
        if (end - start).days + 1 >= MIN_EXPECTED_DAYS:
            return end
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def _expected_fees(contract: Contract, start: date, end: date) -> Fees:
    """Return the fees a supplier is expected to charge on a bill."""

    def months(rule: FeeRule) -> tuple[Decimal, ...]:
        if rule is FeeRule.BY_DAY:
            return tuple(_months_by_day(start, end))
        days = (end - start).days + 1
        if (
            rule is FeeRule.SKIP_PARTIAL_FIRST_BILL
            and start == contract.start
            and days < FULL_BILL_DAYS
        ):
            return ()
        return (ONE,)

    return Fees(
        cav_months=months(contract.cav_rule),
        dgeg_months=sum(months(contract.dgeg_rule), ZERO),
        cav_on_own_invoice=contract.cav_on_own_invoice,
    )


def _months_by_day(start: date, end: date) -> Iterator[Decimal]:
    """Yield the share of each calendar month that a bill covers."""
    while start <= end:
        days_in_month = monthrange(start.year, start.month)[1]
        month_end = min(start.replace(day=days_in_month), end)
        days = Decimal((month_end - start).days + 1)
        yield (days / days_in_month).quantize(CENT)
        start = month_end + ONE_DAY


def _usage_by_period(used: Counters, priced: Mapping[Period, Decimal]) -> Counters:
    """Add up the meter's counters into the periods that have a price."""
    if used.keys() == priced.keys():
        return used
    total = sum(used.values(), ZERO)
    if priced.keys() == {Period.SIMPLES}:
        return {Period.SIMPLES: total}
    if priced.keys() == {Period.VAZIO, Period.FORA_DE_VAZIO} and Period.VAZIO in used:
        vazio = used[Period.VAZIO]
        return {Period.VAZIO: vazio, Period.FORA_DE_VAZIO: total - vazio}
    raise ValueError("The meter doesn't have the counters this tariff needs")
