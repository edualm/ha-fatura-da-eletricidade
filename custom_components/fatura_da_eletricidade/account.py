"""Work out bills from contracts, meter readings and invoice details.

Nothing calculated is stored: every bill is worked out again from this data, so
correcting a price, a reading or a date also corrects the bills it affects.

This module has no Home Assistant dependencies.
"""

from __future__ import annotations

from bisect import bisect_left
from calendar import monthrange
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from copy import copy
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
    IndexKind,
    Period,
    Segment,
    Terms,
    calculate_bill,
    power_price,
    reduced_vat_kwh,
    tax_rules_on,
)
from .market import (
    MARKET_STEP,
    MIN_COVERAGE,
    Market,
    MarketPrice,
    MissingLossesError,
)

ONE_DAY = timedelta(days=1)
# A closing day sooner than this belongs to the next month's bill.
MIN_EXPECTED_DAYS = 15
# A bill with fewer days than the shortest month is a partial one.
FULL_BILL_DAYS = 28
# Invoices use whole kWh, so they can be slightly ahead of the meter's counters.
READING_TOLERANCE = ONE
KWH_STEP = Decimal("0.001")
PRICE_STEP = Decimal("0.00001")
# Suppliers bill estimates, which can be this far from what the meter showed.
MAX_ESTIMATE_ERROR = Decimal(500)
# More than the highest normal low voltage power can use in a day.
MAX_DAILY_KWH = Decimal(1000)
# Projections follow the average usage of this many days.
PROJECTION_DAYS = 30

type Counters = Mapping[Period, Decimal]


class Problem(StrEnum):
    """Why bills can't be worked out."""

    CLOSING_DAY = "closing_day"
    CONTRACT_WITHOUT_PRICES = "contract_without_prices"
    PRICES_SAME_DAY = "prices_same_day"
    CONTRACTS_SAME_DAY = "contracts_same_day"
    INVOICE_DATES = "invoice_dates"
    INVOICES_OVERLAP = "invoices_overlap"
    INVOICE_OUTSIDE_CONTRACT = "invoice_outside_contract"
    INVOICE_COUNTERS = "invoice_counters"
    READINGS_DIFFER = "readings_differ"
    COUNTERS_WENT_DOWN = "counters_went_down"
    TARIFF_NEEDS_COUNTERS = "tariff_needs_counters"
    LOSSES_MISSING = "losses_missing"
    METER_CHANGES_SAME_DAY = "meter_changes_same_day"
    METER_COUNTERS = "meter_counters"


class AccountError(ValueError):
    """The data contradicts itself, so any bill could be wrong."""

    def __init__(self, problem: Problem, message: str, day: date | None = None) -> None:
        """Keep what is wrong and, when it helps, the day it happened."""
        super().__init__(message)
        self.problem = problem
        self.day = day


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
            raise AccountError(
                Problem.CLOSING_DAY, "The closing day must be between 1 and 31"
            )
        days = sorted(dated.valid_from for dated in self.terms)
        if not days or days[0] > self.start:
            raise AccountError(
                Problem.CONTRACT_WITHOUT_PRICES,
                "A contract needs prices from its first day",
            )
        if len(set(days)) != len(days):
            raise AccountError(
                Problem.PRICES_SAME_DAY, "Only one set of prices can start on each day"
            )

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
    # Months of each fee, when they aren't the ones the contract's rules give.
    cav_months: Decimal | None = None
    dgeg_months: Decimal | None = None
    total: Decimal | None = None

    def __post_init__(self) -> None:
        """Reject impossible dates."""
        if self.end < self.start:
            raise AccountError(
                Problem.INVOICE_DATES, "An invoice can't end before it starts"
            )


@dataclass(frozen=True, kw_only=True)
class MeterChange:
    """A meter that was replaced by another one of the same kind."""

    # The reading at the end of this day is already the new meter's.
    day: date
    # What the old meter showed when it was removed.
    old: Counters
    # What the new meter showed when it was installed.
    new: Counters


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


@dataclass(frozen=True, kw_only=True)
class MonthCost:
    """What a calendar month has cost so far."""

    start: date
    through: date
    bills: Sequence[Bill]
    estimated: bool

    @property
    def total(self) -> Decimal:
        """Return the cost including VAT."""
        return sum((bill.total for bill in self.bills), ZERO)

    @property
    def kwh(self) -> Decimal:
        """Return the usage."""
        return sum((bill.kwh for bill in self.bills), ZERO)


class Account:
    """Everything known about the electricity supplied to a home."""

    def __init__(
        self,
        *,
        contracts: Sequence[Contract],
        readings: Mapping[date, Counters],
        invoices: Sequence[Invoice] = (),
        meter_changes: Sequence[MeterChange] = (),
        large_family: bool = False,
        market: Market | None = None,
    ) -> None:
        """Set up the account.

        Readings are the meter's counters at the end of each day. The counters on
        an invoice take precedence, as those are the ones that were billed. Both
        are what the meter in use on that day showed.

        Bills with an indexed tariff need the market, and are left out while its
        prices for those days aren't known.
        """
        self._market = market
        self._contracts = sorted(contracts, key=lambda contract: contract.start)
        self._invoices = sorted(invoices, key=lambda invoice: invoice.start)
        self._large_family = large_family
        billed = {
            invoice.end: invoice.counters
            for invoice in self._invoices
            if invoice.counters is not None
        }
        _validate_meters(readings, billed, meter_changes)
        self._measured, self._billed = (
            {
                day: _on_first_meter(day, shown, meter_changes)
                for day, shown in counters.items()
            }
            for counters in (readings, billed)
        )
        self._validate()
        self._readings = self._reconcile()
        self._reading_days = sorted(self._readings)

    def _validate(self) -> None:
        """Reject data that would bill days twice or with the wrong contract."""
        for contract, following in pairwise(self._contracts):
            if contract.start == following.start:
                raise AccountError(
                    Problem.CONTRACTS_SAME_DAY,
                    "Only one contract can start on each day",
                    contract.start,
                )
        for invoice, following in pairwise(self._invoices):
            if following.start <= invoice.end:
                raise AccountError(
                    Problem.INVOICES_OVERLAP, "Invoices can't overlap", invoice.end
                )
        for invoice in self._invoices:
            if not any(
                contract.start <= invoice.start and (end is None or invoice.end <= end)
                for contract, end in self._contract_periods()
            ):
                raise AccountError(
                    Problem.INVOICE_OUTSIDE_CONTRACT,
                    "An invoice must belong to a single contract",
                    invoice.start,
                )
        for counters, tolerance in (
            (self._measured, READING_TOLERANCE),
            (self._billed, MAX_ESTIMATE_ERROR),
        ):
            for day, following in pairwise(sorted(counters)):
                if _went_down(counters[day], counters[following], tolerance):
                    raise AccountError(
                        Problem.COUNTERS_WENT_DOWN,
                        f"The meter's counters went down by {following}",
                        following,
                    )
        for day, billed in self._billed.items():
            before = max((d for d in self._measured if d <= day), default=None)
            after = min((d for d in self._measured if d >= day), default=None)
            if (
                before is not None
                and _went_down(self._measured[before], billed, MAX_ESTIMATE_ERROR)
            ) or (
                after is not None
                and _went_down(billed, self._measured[after], MAX_ESTIMATE_ERROR)
            ):
                raise AccountError(
                    Problem.INVOICE_COUNTERS,
                    f"The invoice's counters on {day} are far from the meter's",
                    day,
                )

    def _reconcile(self) -> dict[date, Counters]:
        """Fit the meter's readings around the counters that were billed.

        When a supplier bills more than was used, the next bill only charges what
        goes beyond that, and the other way around.
        """
        readings = dict(self._measured)
        for day, counters in self._measured.items():
            fitted = dict(counters)
            if before := max((d for d in self._billed if d < day), default=None):
                billed = self._billed[before]
                fitted = {p: max(kwh, billed[p]) for p, kwh in fitted.items()}
            if after := min((d for d in self._billed if d > day), default=None):
                billed = self._billed[after]
                fitted = {p: min(kwh, billed[p]) for p, kwh in fitted.items()}
            readings[day] = fitted
        return readings | self._billed

    def bills(self) -> list[AccountBill]:
        """Return every bill the readings cover, oldest first.

        Bills that started before the first reading are left out, because their
        usage isn't known, and so are those from before the first tax rules.
        """
        bills = (self._bill(*period) for period in self._covered_periods())
        return [bill for bill in bills if bill is not None]

    def bill_on(self, day: date) -> AccountBill | None:
        """Return the bill that includes a day."""
        for period in self._covered_periods():
            if period[1] <= day <= period[2]:
                return self._bill(*period)
        return None

    def last_bill(self, day: date) -> AccountBill | None:
        """Return the latest bill that closed before a day."""
        closed = [period for period in self._covered_periods() if period[2] < day]
        return self._bill(*closed[-1]) if closed else None

    def projected_bill(self, day: date) -> AccountBill | None:
        """Return the bill that includes a day as it should be once it closes.

        The remaining days get the average usage of the latest full ones, at the
        prices already known for them. The day itself isn't over, so its reading
        only counts if it is already above that average.
        """
        current = self.bill_on(day)
        full_days = [d for d in self._reading_days if d < day]
        if current is None or not full_days:
            return None
        last = full_days[-1]
        first = next(
            d for d in full_days if d >= last - timedelta(days=PROJECTION_DAYS)
        )
        if first == last:
            return None
        older, newer = self._readings[first], self._readings[last]
        latest = self._readings[self._reading_days[-1]]
        ahead, elapsed = (current.end - last).days, (last - first).days
        closing = {
            period: max(
                kwh + ((kwh - older[period]) * ahead / elapsed).quantize(KWH_STEP),
                latest[period],
            )
            for period, kwh in newer.items()
        }
        projection = copy(self)
        projection._readings = self._readings | {current.end: closing}
        projection._reading_days = sorted(projection._readings)
        return projection.bill_on(day)

    def month(self, day: date) -> MonthCost | None:
        """Return the cost of a day's calendar month until that day.

        It is what a bill for those days would be, with one month of fees. It
        isn't known when readings started after the month did.
        """
        if not self._reading_days or not self._contracts:
            return None
        start = max(
            day.replace(day=1), self._contracts[0].start, TAX_RULES[0].valid_from
        )
        through = min(day, self._reading_days[-1])
        if start <= self._reading_days[0] or start > through:
            return None
        bills = []
        estimated = False
        for contract, contract_end in self._contract_periods():
            first = max(start, contract.start)
            last = min(through, contract_end or through)
            if first > last:
                continue
            if (split := self._segments(contract, first, last)) is None:
                return None
            segments, guessed = split
            months = ZERO if bills else ONE
            fees = Fees(
                cav_months=(months,),
                dgeg_months=months,
                cav_on_own_invoice=contract.cav_on_own_invoice,
            )
            bills.append(self._calculate(contract, segments, fees))
            estimated |= guessed
        return MonthCost(start=start, through=through, bills=bills, estimated=estimated)

    def energy_price(self, counter: Period, day: date) -> Decimal | None:
        """Return what one more kWh on a counter costs, with taxes and discounts.

        Usage pays reduced VAT until the current bill reaches its limit. Without
        a current bill there is no way to tell, so the price isn't known.

        With an index it is the price of this quarter hour, or the average since
        the bill started.
        """
        contract = self._contract_on(day)
        if contract is None or day < TAX_RULES[0].valid_from:
            return None
        terms, rules = contract.terms_on(day), tax_rules_on(day)
        price = terms.energy_per_kwh[_priced_period(counter, terms.energy_per_kwh)]
        vat_rate = rules.vat_standard
        by_usage = terms.contracted_kva <= rules.reduced_energy_max_kva
        averaged = terms.index is not None and terms.index.kind is IndexKind.AVERAGE
        current = self.bill_on(day) if by_usage or averaged else None
        if current is None and (by_usage or averaged):
            return None
        if terms.index is not None:
            market = self._current_market_price(terms, current)
            if market is None:
                return None
            price += market
        if by_usage and current is not None:
            limit = reduced_vat_kwh(
                (current.end - current.start).days + 1,
                terms.contracted_kva,
                rules,
                large_family=self._large_family,
                whole_kwh=contract.whole_kwh_limit,
            )
            if current.bill.kwh < limit:
                vat_rate = rules.vat_reduced
        energy = price * (1 - terms.energy_discount) * (1 + vat_rate)
        return (energy + rules.iec_per_kwh * (1 + rules.vat_standard)).quantize(
            PRICE_STEP
        )

    def power_price(self, day: date) -> Decimal | None:
        """Return what contracted power costs on a day, with VAT and discounts.

        It only depends on the contract, so it is known without any readings.
        """
        contract = self._contract_on(day)
        if contract is None or day < TAX_RULES[0].valid_from:
            return None
        return power_price(contract.terms_on(day), tax_rules_on(day)).quantize(
            PRICE_STEP
        )

    def _covered_periods(
        self,
    ) -> list[tuple[Contract, date, date, Invoice | None]]:
        """Return the billing periods whose usage is known, oldest first.

        Those that started before the first reading are left out, and so are
        those from before the first tax rules.
        """
        if not self._reading_days:
            return []
        first = max(self._reading_days[0] + ONE_DAY, TAX_RULES[0].valid_from)
        return [
            period
            for period in self._billing_periods(self._reading_days[-1])
            if period[1] >= first
        ]

    def _contract_on(self, day: date) -> Contract | None:
        """Return the contract in force on a day."""
        for contract, end in self._contract_periods():
            if contract.start <= day and (end is None or day <= end):
                return contract
        return None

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
                    end = expected_end(start, contract.closing_day)
                    if invoice is not None:
                        end = min(end, invoice.start - ONE_DAY)
                        invoice = None
                    if contract_end is not None:
                        end = min(end, contract_end)
                yield contract, start, end, invoice
                start = end + ONE_DAY

    def _bill(
        self, contract: Contract, start: date, end: date, invoice: Invoice | None
    ) -> AccountBill | None:
        """Calculate the bill for a billing period, up to the last reading."""
        through = min(end, self._reading_days[-1])
        if (split := self._segments(contract, start, through)) is None:
            return None
        segments, estimated = split
        fees = _expected_fees(contract, start, end)
        if invoice is not None and invoice.cav_months is not None:
            fees = replace(fees, cav_months=(invoice.cav_months,))
        if invoice is not None and invoice.dgeg_months is not None:
            fees = replace(fees, dgeg_months=invoice.dgeg_months)
        return AccountBill(
            contract=contract,
            start=start,
            end=end,
            through=through,
            bill=self._calculate(contract, segments, fees),
            estimated=estimated,
            invoice=invoice,
        )

    def _calculate(
        self, contract: Contract, segments: Sequence[Segment], fees: Fees
    ) -> Bill:
        """Calculate a bill with the contract's settings."""
        return calculate_bill(
            segments,
            fees=fees,
            large_family=self._large_family,
            whole_kwh_limit=contract.whole_kwh_limit,
        )

    def _segments(
        self, contract: Contract, start: date, through: date
    ) -> tuple[list[Segment], bool] | None:
        """Split days wherever terms change, and tell whether anything was guessed.

        Returns nothing if the market's prices aren't known.
        """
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
        guessed = False
        for segment_start, segment_end in zip(starts, ends, strict=True):
            terms = contract.terms_on(segment_start)
            if terms.index is not None:
                priced = self._indexed(
                    terms, segment_start, segment_end, start, through
                )
                if priced is None:
                    return None
                terms, estimate = priced
                guessed |= estimate
            used = _used(
                self.counters_on(segment_start - ONE_DAY),
                self.counters_on(segment_end),
            )
            segments.append(
                Segment(
                    start=segment_start,
                    end=segment_end,
                    kwh=_usage_by_period(used, terms.energy_per_kwh),
                    terms=terms,
                )
            )
        guessed |= any(day not in self._readings for day in (start - ONE_DAY, *ends))
        return segments, guessed

    def _indexed(
        self, terms: Terms, start: date, end: date, bill_start: date, bill_end: date
    ) -> tuple[Terms, bool] | None:
        """Add the market's part to the energy prices of some days."""
        if self._market is None or terms.index is None:
            return None
        try:
            if terms.index.kind is IndexKind.AVERAGE:
                average = self._market.average(bill_start, bill_end, terms.index)
                prices = (
                    None
                    if average is None
                    else dict.fromkeys(terms.energy_per_kwh, average)
                )
            else:
                prices = self._weighted_prices(terms, start, end)
        except MissingLossesError as err:
            raise AccountError(Problem.LOSSES_MISSING, str(err), err.day) from err
        if prices is None:
            return None
        priced = replace(
            terms,
            index=None,
            energy_per_kwh={
                period: fixed + prices[period].price
                for period, fixed in terms.energy_per_kwh.items()
            },
        )
        return priced, any(price.estimated for price in prices.values())

    def _weighted_prices(
        self, terms: Terms, start: date, end: date
    ) -> dict[Period, MarketPrice] | None:
        """Return each period's average market price, weighted by usage.

        Days that haven't come yet cost the same as the known ones, or as the
        latest ones when none is known.
        """
        if (market := self._market) is None or (index := terms.index) is None:
            return None
        past = _days(start, min(end, market.today))
        days = past or _days(market.today - timedelta(PROJECTION_DAYS), market.today)
        cost: dict[Period, Decimal] = dict.fromkeys(terms.energy_per_kwh, ZERO)
        kwh = dict(cost)
        plain: dict[Period, list[Decimal]] = {period: [] for period in cost}
        estimated = dict.fromkeys(cost, False)
        known = 0
        for day in days:
            used = self._used_on(day) if past else {}
            found = False
            for counter in self._readings[self._reading_days[0]]:
                price = market.day(day, counter, index)
                if price is None:
                    continue
                found = True
                period = _priced_period(counter, terms.energy_per_kwh)
                amount = used.get(counter, ZERO)
                cost[period] += amount * price.price
                kwh[period] += amount
                plain[period].append(price.price)
                estimated[period] |= price.estimated and amount > 0
            known += found
        if known < len(days) * MIN_COVERAGE or not all(plain.values()):
            return None
        return {
            period: MarketPrice(
                price=(
                    cost[period] / kwh[period]
                    if kwh[period]
                    else sum(plain[period], ZERO) / len(plain[period])
                ).quantize(MARKET_STEP),
                estimated=estimated[period] or known < len(days),
            )
            for period in cost
        }

    def _used_on(self, day: date) -> Counters:
        """Return the usage of a day."""
        return _used(self.counters_on(day - ONE_DAY), self.counters_on(day))

    def _current_market_price(
        self, terms: Terms, current: AccountBill | None
    ) -> Decimal | None:
        """Return the market's part of the price of the energy used now."""
        if self._market is None or terms.index is None:
            return None
        try:
            if terms.index.kind is IndexKind.QUARTER_HOUR:
                return self._market.current(terms.index)
            if current is None:
                return None
            average = self._market.average(current.start, current.through, terms.index)
        except MissingLossesError as err:
            raise AccountError(Problem.LOSSES_MISSING, str(err), err.day) from err
        return average.price if average else None

    def counters_on(self, day: date) -> Counters:
        """Return the counters at the end of a day, spreading usage if needed.

        They go on from the first meter's, even if it was replaced.
        """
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


def _days(first: date, last: date) -> list[date]:
    """Return the days from one to another, both included."""
    return [first + ONE_DAY * n for n in range((last - first).days + 1)]


def _on_first_meter(
    day: date, counters: Counters, changes: Iterable[MeterChange]
) -> Counters:
    """Return what the first meter would show if it had never been replaced."""
    for change in changes:
        if change.day <= day:
            counters = {
                period: kwh + change.old[period] - change.new[period]
                for period, kwh in counters.items()
            }
    return counters


def follows(
    older_day: date,
    older: Counters,
    newer_day: date,
    newer: Counters,
    changes: Iterable[MeterChange] = (),
) -> bool:
    """Return whether one reading can come after another."""
    if older.keys() != newer.keys():
        return False
    changes = list(changes)
    older = _on_first_meter(older_day, older, changes)
    newer = _on_first_meter(newer_day, newer, changes)
    most = MAX_DAILY_KWH * ((newer_day - older_day).days + 1)
    return all(
        -READING_TOLERANCE <= newer[period] - older[period] <= most for period in older
    )


def _validate_meters(
    readings: Mapping[date, Counters],
    billed: Mapping[date, Counters],
    changes: Sequence[MeterChange],
) -> None:
    """Reject meters whose counters don't go with the readings."""
    shown = [*readings.values(), *billed.values()]
    shown += [counters for change in changes for counters in (change.old, change.new)]
    if len({frozenset(counters) for counters in shown}) > 1:
        raise AccountError(
            Problem.READINGS_DIFFER, "All readings must have the same counters"
        )
    for change, following in pairwise(sorted(changes, key=lambda change: change.day)):
        if change.day == following.day:
            raise AccountError(
                Problem.METER_CHANGES_SAME_DAY,
                "A meter can only be replaced once a day",
                change.day,
            )
    for change in changes:
        before = max((day for day in readings if day < change.day), default=None)
        after = min((day for day in readings if day >= change.day), default=None)
        removed = change.day - ONE_DAY
        if (
            before is not None
            and not follows(before, readings[before], removed, change.old, changes)
        ) or (
            after is not None
            and not follows(change.day, change.new, after, readings[after], changes)
        ):
            raise AccountError(
                Problem.METER_COUNTERS,
                f"The counters of the meter replaced on {change.day} don't fit",
                change.day,
            )


def _went_down(older: Counters, newer: Counters, tolerance: Decimal) -> bool:
    """Return whether any counter dropped by more than some kWh."""
    return any(newer[period] < older[period] - tolerance for period in older)


def _used(older: Counters, newer: Counters) -> Counters:
    """Return the usage between two readings."""
    return {period: max(newer[period] - older[period], ZERO) for period in older}


def expected_end(start: date, closing_day: int) -> date:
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


def _priced_period(counter: Period, priced: Collection[Period]) -> Period:
    """Return the period whose price a meter's counter pays."""
    if counter in priced:
        return counter
    if set(priced) == {Period.SIMPLES}:
        return Period.SIMPLES
    if set(priced) == {Period.VAZIO, Period.FORA_DE_VAZIO} and counter in (
        Period.PONTA,
        Period.CHEIAS,
    ):
        return Period.FORA_DE_VAZIO
    raise AccountError(
        Problem.TARIFF_NEEDS_COUNTERS,
        "The meter doesn't have the counters this tariff needs",
    )


def _usage_by_period(used: Counters, priced: Collection[Period]) -> Counters:
    """Add up the meter's counters into the periods that have a price."""
    usage = dict.fromkeys(priced, ZERO)
    for counter, kwh in used.items():
        usage[_priced_period(counter, priced)] += kwh
    return usage
