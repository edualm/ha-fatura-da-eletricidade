"""Check how bills are put together from contracts, readings and invoices."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from itertools import pairwise

import pytest

from custom_components.fatura_da_eletricidade.account import (
    Account,
    AccountBill,
    AccountError,
    Contract,
    DatedTerms,
    FeeRule,
    Invoice,
    MeterChange,
    Problem,
)
from custom_components.fatura_da_eletricidade.billing import (
    LineKind,
    Period,
    Terms,
)
from custom_components.fatura_da_eletricidade.readings import merge_history

from .test_invoices import EDP_2025, EDP_2026, GALP_2025

ONE_DAY = timedelta(days=1)


def tri(vazio: str | int, ponta: str | int, cheias: str | int) -> dict[Period, D]:
    """Return the counters of a tri-hourly meter."""
    return {
        Period.VAZIO: D(vazio),
        Period.PONTA: D(ponta),
        Period.CHEIAS: D(cheias),
    }


def simple(kwh: str | int) -> dict[Period, D]:
    """Return the counter of a single-rate meter."""
    return {Period.SIMPLES: D(kwh)}


def contract(start: date, terms: Terms = EDP_2026, closing_day: int = 29) -> Contract:
    """Return a contract whose prices never change."""
    return Contract(
        supplier="Test",
        start=start,
        closing_day=closing_day,
        terms=[DatedTerms(valid_from=start, terms=terms)],
    )


def periods(bills: list[AccountBill]) -> list[tuple[date, date]]:
    """Return the billing period of each bill."""
    return [(bill.start, bill.end) for bill in bills]


def usage(bill: AccountBill) -> D:
    """Return the kWh on a bill."""
    lines = bill.bill.lines
    return sum((x.quantity for x in lines if x.kind is LineKind.ENERGY), D(0))


GALP = Contract(
    supplier="Galp",
    # The contract is older, but this is the first day with readings.
    start=date(2025, 6, 30),
    closing_day=5,
    terms=[DatedTerms(valid_from=date(2025, 6, 30), terms=GALP_2025)],
    cav_rule=FeeRule.BY_DAY,
)
EDP = Contract(
    supplier="EDP",
    start=date(2025, 7, 6),
    closing_day=29,
    terms=[
        DatedTerms(
            valid_from=date(2025, 7, 6),
            terms=EDP_2025,
            discount_until=date(2026, 7, 5),
        )
    ],
    cav_rule=FeeRule.SKIP_PARTIAL_FIRST_BILL,
    dgeg_rule=FeeRule.SKIP_PARTIAL_FIRST_BILL,
    cav_on_own_invoice=True,
)
# Real usage, with the meter starting from zero.
SWITCH_READINGS = {
    date(2025, 6, 29): tri(0, 0, 0),
    date(2025, 7, 5): tri(40, 20, 51),
    date(2025, 7, 29): tri(160, 79, 184),
    date(2025, 8, 29): tri(311, 145, 351),
}


def test_supplier_switch_matches_the_invoices() -> None:
    """The real switch gives the real totals, with one correction for Galp's CAV."""
    galp_invoice = Invoice(
        start=date(2025, 6, 30),
        end=date(2025, 7, 5),
        cav_months=D("0.96"),
        total=D("25.80"),
    )
    account = Account(
        contracts=[EDP, GALP], readings=SWITCH_READINGS, invoices=[galp_invoice]
    )
    bills = account.bills()

    assert [bill.contract.supplier for bill in bills] == ["Galp", "EDP", "EDP"]
    assert periods(bills) == [
        (date(2025, 6, 30), date(2025, 7, 5)),
        (date(2025, 7, 6), date(2025, 7, 29)),
        (date(2025, 7, 30), date(2025, 8, 29)),
    ]
    assert [bill.bill.total for bill in bills] == [D("25.80"), D("61.08"), D("78.83")]
    assert not any(bill.estimated or bill.is_open for bill in bills)
    assert [bill.difference for bill in bills] == [D(0), None, None]


def test_fees_by_day_follow_calendar_months() -> None:
    """Without a correction, Galp's CAV covers 1 day of June and 5 of July."""
    bills = Account(contracts=[GALP, EDP], readings=SWITCH_READINGS).bills()
    cav = [x.quantity for x in bills[0].bill.lines if x.kind is LineKind.CAV]
    assert cav == [D("0.03"), D("0.16")]


def test_full_first_bill_has_fees() -> None:
    """Only a partial first bill goes without the monthly fees."""
    start = date(2026, 3, 30)
    skipping = replace(contract(start), cav_rule=FeeRule.SKIP_PARTIAL_FIRST_BILL)
    readings = {start - ONE_DAY: simple(0), date(2026, 4, 29): simple(300)}
    [bill] = Account(contracts=[skipping], readings=readings).bills()
    cav = [x.quantity for x in bill.bill.lines if x.kind is LineKind.CAV]
    assert cav == [D(1)]


def test_vat_limit_settings_reach_the_bill() -> None:
    """Large families and suppliers that don't round get their own limit."""
    start = date(2026, 3, 30)
    exact = replace(contract(start), whole_kwh_limit=False)
    readings = {start - ONE_DAY: simple(0), date(2026, 4, 29): simple(500)}
    [normal] = Account(contracts=[exact], readings=readings).bills()
    [large] = Account(contracts=[exact], readings=readings, large_family=True).bills()
    assert normal.bill.lines[0].quantity == D("206.67")
    assert large.bill.lines[0].quantity == D(310)


def test_price_change_splits_the_bill() -> None:
    """A new price on 1 January leaves December's usage as it was."""
    start = date(2026, 12, 30)
    new_year = date(2027, 1, 1)
    old = contract(start)
    cheaper = replace(EDP_2026, energy_per_kwh={Period.SIMPLES: D("0.15")})
    changed = replace(
        old, terms=[*old.terms, DatedTerms(valid_from=new_year, terms=cheaper)]
    )
    readings = {
        start - ONE_DAY: simple(0),
        date(2026, 12, 31): simple(40),
        date(2027, 1, 29): simple(500),
    }
    [bill] = Account(contracts=[changed], readings=readings).bills()

    december = [x for x in bill.bill.lines if x.end == date(2026, 12, 31)]
    january = [x for x in bill.bill.lines if x.start == new_year]
    assert {x.unit_price for x in december} == {D("0.1671"), D("0.5203")}
    assert {x.unit_price for x in january} == {D("0.15"), D("0.5203")}
    kwh = [
        sum(x.quantity for x in lines if x.kind is LineKind.ENERGY)
        for lines in (december, january)
    ]
    assert kwh == [D(40), D(460)]
    assert not bill.estimated


def test_price_change_applies_on_its_first_day() -> None:
    """A price that starts today is already used for today's readings."""
    start, today = date(2026, 12, 30), date(2027, 1, 1)
    old = contract(start)
    new = DatedTerms(valid_from=today, terms=EDP_2025)
    readings = {
        start - ONE_DAY: simple(0),
        today - ONE_DAY: simple(40),
        today: simple(55),
    }
    [bill] = Account(
        contracts=[replace(old, terms=[*old.terms, new])], readings=readings
    ).bills()
    todays = [x for x in bill.bill.lines if x.start == today]
    assert {x.unit_price for x in todays} == {D("0.1675"), D("0.5467")}


def test_missing_reading_is_estimated() -> None:
    """Usage is spread by day when nobody read the meter on the day it changed."""
    start = date(2026, 12, 30)
    old = contract(start)
    changed = replace(
        old, terms=[*old.terms, DatedTerms(valid_from=date(2027, 1, 1), terms=EDP_2025)]
    )
    readings = {start - ONE_DAY: simple(0), date(2027, 1, 29): simple(310)}
    [bill] = Account(contracts=[changed], readings=readings).bills()

    december = [x for x in bill.bill.lines if x.end == date(2026, 12, 31)]
    kwh = sum(x.quantity for x in december if x.kind is LineKind.ENERGY)
    assert (kwh, usage(bill), bill.estimated) == (D(20), D(310), True)


def test_discount_ends_on_its_last_day() -> None:
    """The day after the discount pays the full price."""
    assert EDP.terms_on(date(2026, 7, 5)).energy_discount == D("0.2")
    full_price = EDP.terms_on(date(2026, 7, 6))
    assert (full_price.energy_discount, full_price.power_discount) == (0, 0)

    readings = {date(2026, 6, 29): simple(0), date(2026, 7, 29): simple(300)}
    last = Account(contracts=[EDP], readings=readings).bills()[-1]
    power = [x for x in last.bill.lines if x.kind is LineKind.POWER]
    assert [(x.quantity, x.net) for x in power] == [
        (D(6), D("2.62")),
        (D(24), D("13.12")),
    ]


def test_repeated_terms_do_not_split_the_bill() -> None:
    """Saving the same prices again changes nothing."""
    start = date(2026, 3, 30)
    once = contract(start)
    again = DatedTerms(valid_from=date(2026, 4, 10), terms=EDP_2026)
    twice = replace(once, terms=[*once.terms, again])
    readings = {start - ONE_DAY: simple(0), date(2026, 4, 29): simple(300)}
    bills = [
        Account(contracts=[c], readings=readings).bills()[0].bill for c in (once, twice)
    ]
    assert bills[0] == bills[1]


def test_open_bill_stops_at_the_last_reading() -> None:
    """The current bill covers the days so far and knows when it should close."""
    readings = {date(2026, 11, 29): simple(0), date(2026, 12, 10): simple(200)}
    [bill] = Account(
        contracts=[contract(date(2026, 11, 30))], readings=readings
    ).bills()
    assert (bill.through, bill.end) == (date(2026, 12, 10), date(2026, 12, 29))
    assert bill.is_open
    power = [x.quantity for x in bill.bill.lines if x.kind is LineKind.POWER]
    assert power == [D(11)]


def test_invoice_moves_the_following_bills() -> None:
    """A bill closed two days early doesn't leave a two-day bill behind."""
    start = date(2026, 3, 30)
    readings = {start - ONE_DAY: simple(0), date(2026, 5, 29): simple(600)}
    invoice = Invoice(start=start, end=date(2026, 4, 27), counters=simple(290))
    bills = Account(
        contracts=[contract(start)], readings=readings, invoices=[invoice]
    ).bills()
    assert periods(bills) == [
        (start, date(2026, 4, 27)),
        (date(2026, 4, 28), date(2026, 5, 29)),
    ]
    assert [usage(bill) for bill in bills] == [D(290), D(310)]


def test_days_before_an_invoice_are_still_billed() -> None:
    """An invoice that starts mid-period cuts the expected bill before it."""
    start, invoiced = date(2026, 3, 30), date(2026, 4, 20)
    readings = {start - ONE_DAY: simple(0), date(2026, 5, 19): simple(510)}
    invoice = Invoice(start=invoiced, end=date(2026, 5, 19))
    bills = Account(
        contracts=[contract(start)], readings=readings, invoices=[invoice]
    ).bills()
    assert periods(bills) == [(start, invoiced - ONE_DAY), (invoiced, invoice.end)]
    assert [bill.invoice for bill in bills] == [None, invoice]


def test_invoice_counters_replace_the_reading() -> None:
    """The counters that were billed win over the ones read at home."""
    start, end = date(2026, 3, 30), date(2026, 4, 29)
    readings = {start - ONE_DAY: simple(0), end: simple("300.7")}
    invoice = Invoice(start=start, end=end, counters=simple(299), total=D("60.00"))
    [bill] = Account(
        contracts=[contract(start)], readings=readings, invoices=[invoice]
    ).bills()
    assert usage(bill) == D(299)
    assert bill.difference == bill.bill.total - D("60.00")


@pytest.mark.parametrize(
    ("closing_day", "expected"),
    [
        (31, [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)]),
        (5, [date(2027, 2, 5), date(2027, 3, 5), date(2027, 4, 5)]),
    ],
)
def test_expected_closing_days(closing_day: int, expected: list[date]) -> None:
    """Closing days fit short months and calendar months work too."""
    start = expected[0].replace(day=1) if closing_day == 31 else date(2027, 1, 6)
    readings = {start - ONE_DAY: simple(0), expected[-1]: simple(900)}
    bills = Account(
        contracts=[contract(start, closing_day=closing_day)], readings=readings
    ).bills()
    assert [bill.end for bill in bills] == expected


def test_every_day_and_kwh_is_billed_once() -> None:
    """Over a year with a switch and price changes, nothing is lost or repeated."""
    first, switch, last = date(2025, 3, 1), date(2025, 9, 17), date(2026, 3, 31)
    old = contract(first, GALP_2025, closing_day=5)
    old = replace(
        old,
        terms=[*old.terms, DatedTerms(valid_from=date(2025, 6, 20), terms=EDP_2025)],
    )
    days = (last - first).days + 1
    readings = {
        first + timedelta(days=n - 1): tri(n * 4, n * 2, f"{n * 5}.5")
        for n in range(0, days + 1, 3)
    } | {last: tri(days * 4, days * 2, f"{days * 5}.5")}
    bills = Account(contracts=[old, contract(switch)], readings=readings).bills()

    assert bills[0].start == first
    assert bills[-1].through == last
    for bill, following in pairwise(bills):
        assert following.start == bill.end + ONE_DAY
    assert sum(usage(bill) for bill in bills) == D(days * 11)
    assert {bill.end for bill in bills} >= {switch - ONE_DAY}


@pytest.mark.parametrize(
    ("prices", "expected"),
    [
        ({Period.SIMPLES: D("0.2")}, {Period.SIMPLES: D(100)}),
        (
            {Period.VAZIO: D("0.1"), Period.FORA_DE_VAZIO: D("0.2")},
            {Period.VAZIO: D(50), Period.FORA_DE_VAZIO: D(50)},
        ),
        (tri("0.1", "0.3", "0.2"), tri(50, 20, 30)),
    ],
)
def test_tariffs_share_the_same_meter(
    prices: Mapping[Period, D], expected: Mapping[Period, D]
) -> None:
    """Changing tariff type needs no new readings."""
    start, end = date(2026, 4, 1), date(2026, 4, 30)
    terms = replace(EDP_2026, energy_per_kwh=prices)
    readings = {start - ONE_DAY: tri(0, 0, 0), end: tri(50, 20, 30)}
    [bill] = Account(
        contracts=[contract(start, terms, closing_day=30)], readings=readings
    ).bills()
    energy = {
        x.period: x.quantity for x in bill.bill.lines if x.kind is LineKind.ENERGY
    }
    assert energy == expected


def test_tariff_needs_counters_the_meter_has() -> None:
    """A single counter can't tell off-peak usage apart."""
    start = date(2026, 4, 1)
    terms = replace(EDP_2026, energy_per_kwh=tri("0.1", "0.3", "0.2"))
    readings = {start - ONE_DAY: simple(0), start: simple(10)}
    account = Account(contracts=[contract(start, terms)], readings=readings)
    with pytest.raises(ValueError, match="doesn't have the counters"):
        account.bills()


def test_bills_before_the_first_reading_are_left_out() -> None:
    """Usage from before the first reading isn't guessed."""
    readings = {date(2026, 4, 10): simple(0), date(2026, 6, 10): simple(600)}
    bills = Account(contracts=[contract(date(2026, 1, 1))], readings=readings).bills()
    assert periods(bills) == [
        (date(2026, 4, 30), date(2026, 5, 29)),
        (date(2026, 5, 30), date(2026, 6, 29)),
    ]
    assert Account(contracts=[contract(date(2026, 1, 1))], readings={}).bills() == []


def test_bills_before_the_first_tax_rules_are_left_out() -> None:
    """An old contract doesn't stop recent bills from being calculated."""
    readings = {date(2024, 6, 1): simple(0), date(2025, 3, 1): simple(2730)}
    bills = Account(contracts=[contract(date(2024, 1, 1))], readings=readings).bills()
    assert bills[0].start == date(2025, 1, 30)


def test_small_rounding_dips_are_ignored() -> None:
    """An invoice's whole kWh may be just ahead of the meter; a real drop isn't."""
    start = date(2026, 4, 1)
    first, second = start - ONE_DAY, start
    contracts = [contract(start)]
    readings = {first: simple(100), second: simple("99.4")}
    [bill] = Account(contracts=contracts, readings=readings).bills()
    assert usage(bill) == 0
    with pytest.raises(ValueError, match="went down"):
        Account(contracts=contracts, readings={first: simple(100), second: simple(5)})


def test_rejects_conflicting_data() -> None:
    """Data that can't be right fails instead of giving a plausible bill."""
    start = date(2026, 4, 1)
    base = contract(start)
    invoice = Invoice(start=start, end=date(2026, 4, 29))

    with pytest.raises(ValueError, match="prices from its first day"):
        replace(base, terms=[DatedTerms(valid_from=start + ONE_DAY, terms=EDP_2026)])
    with pytest.raises(ValueError, match="one set of prices"):
        replace(base, terms=[*base.terms, *base.terms])
    with pytest.raises(ValueError, match="closing day"):
        replace(base, closing_day=0)
    with pytest.raises(ValueError, match="before it starts"):
        Invoice(start=start, end=start - ONE_DAY)
    with pytest.raises(ValueError, match="one contract"):
        Account(contracts=[base, base], readings={})
    with pytest.raises(ValueError, match="overlap"):
        Account(contracts=[base], readings={}, invoices=[invoice, invoice])
    with pytest.raises(ValueError, match="single contract"):
        Account(
            contracts=[base, contract(date(2026, 4, 15))],
            readings={},
            invoices=[invoice],
        )
    with pytest.raises(ValueError, match="same counters"):
        Account(
            contracts=[base],
            readings={start: simple(1), start + ONE_DAY: tri(1, 1, 1)},
        )


def test_replaced_meters() -> None:
    """Bills go on when the counters start again, as often as it happens."""
    start = date(2026, 4, 30)
    first, second = date(2026, 5, 10), date(2026, 5, 20)
    end = date(2026, 5, 29)
    changes = [
        MeterChange(day=second, old=simple(110), new=simple(0)),
        MeterChange(day=first, old=simple(5050), new=simple(10)),
    ]
    readings = {
        start - ONE_DAY: simple(5000),
        first - ONE_DAY: simple("5049.5"),
        first: simple(15),
        second - ONE_DAY: simple(109),
        second: simple(3),
        end: simple(40),
    }
    account = Account(
        contracts=[contract(start)], readings=readings, meter_changes=changes
    )
    [bill] = account.bills()
    assert usage(bill) == 50 + 100 + 40

    # The counters on an invoice are the ones of the meter in use by then.
    invoice = Invoice(start=start, end=end, counters=simple(41))
    account = Account(
        contracts=[contract(start)],
        readings=readings,
        meter_changes=changes,
        invoices=[invoice],
    )
    assert usage(account.bills()[0]) == 191


@pytest.mark.parametrize(
    ("day", "old", "new", "problem"),
    [
        (11, 5040, 0, Problem.METER_COUNTERS),
        (11, 50500, 0, Problem.METER_COUNTERS),
        (11, 5050, 20, Problem.METER_COUNTERS),
        (5, 5050, 0, Problem.COUNTERS_WENT_DOWN),
        (11, None, 0, Problem.READINGS_DIFFER),
    ],
)
def test_replaced_meter_must_fit(
    day: int, old: int | None, new: int, problem: Problem
) -> None:
    """Counters that don't go with the readings aren't usage."""
    change = MeterChange(
        day=date(2026, 5, day),
        old=tri(1, 1, 1) if old is None else simple(old),
        new=simple(new),
    )
    readings = {
        date(2026, 5, 1): simple(5000),
        date(2026, 5, 10): simple(5045),
        date(2026, 5, 11): simple(5),
    }
    with pytest.raises(AccountError) as error:
        Account(contracts=[], readings=readings, meter_changes=[change])
    assert error.value.problem is problem


def test_one_replacement_a_day() -> None:
    """Two on the same day could be in any order."""
    change = MeterChange(day=date(2026, 5, 1), old=simple(9), new=simple(0))
    with pytest.raises(AccountError) as error:
        Account(contracts=[], readings={}, meter_changes=[change, change])
    assert error.value.problem is Problem.METER_CHANGES_SAME_DAY


def test_history_from_before_a_replacement() -> None:
    """Older readings are only used once it is known that the meter changed."""
    days = [date(2026, 5, day) for day in (1, 2, 3, 4)]
    history = {days[0]: simple(5000), days[1]: simple(5010)}
    # The first new meter broke before it was read.
    changes = [
        MeterChange(day=days[2], old=simple(5015), new=simple(3000)),
        MeterChange(day=days[3], old=simple(3001), new=simple(0)),
    ]
    readings = {days[3]: simple(5)}
    assert merge_history(readings, history) == readings
    merged = merge_history(readings, history, changes)
    assert merged == history | readings
    account = Account(
        contracts=[contract(days[1])], readings=merged, meter_changes=changes
    )
    assert usage(account.bills()[0]) == 10 + 5 + 1 + 5
