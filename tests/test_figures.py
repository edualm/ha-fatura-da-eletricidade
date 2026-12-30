"""Check the figures for bills and months that aren't over yet."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from custom_components.fatura_da_eletricidade.account import (
    Account,
    AccountError,
    DatedTerms,
    FeeRule,
    Invoice,
    Problem,
)
from custom_components.fatura_da_eletricidade.billing import LineKind, Period

from .test_account import EDP, contract, simple, tri, usage
from .test_invoices import EDP_2025, EDP_2026, GALP_2025

ONE_DAY = timedelta(days=1)
START = date(2026, 11, 30)
END = date(2026, 12, 29)


def steady(first: date, last: date, kwh: int = 10) -> dict[date, dict[Period, D]]:
    """Return daily readings with the same usage every day."""
    days = (last - first).days
    return {first + timedelta(days=n): simple(n * kwh) for n in range(days + 1)}


def test_projection_matches_the_bill_it_predicts() -> None:
    """With steady usage, the projection is the bill that arrives in the end."""
    complete = Account(
        contracts=[contract(START)], readings=steady(START - ONE_DAY, END)
    )
    [final] = complete.bills()
    for today in (START + ONE_DAY * 2, date(2026, 12, 15), END):
        readings = steady(START - ONE_DAY, today)
        # The day isn't over: only some of its usage has been read.
        readings[today] = simple(readings[today][Period.SIMPLES] - 6)
        account = Account(contracts=[contract(START)], readings=readings)
        projected = account.projected_bill(today)
        assert projected is not None
        assert projected.bill == final.bill
        assert account.bill_on(today).bill.total < final.bill.total


def test_projection_uses_known_future_prices() -> None:
    """A price that starts before the bill closes is part of the projection."""
    new = DatedTerms(valid_from=date(2026, 12, 20), terms=EDP_2025)
    base = contract(START)
    changing = replace(base, terms=[*base.terms, new])
    today = date(2026, 12, 10)
    account = Account(
        contracts=[changing], readings=steady(START - ONE_DAY, today - ONE_DAY)
    )
    projected = account.projected_bill(today)
    later = [x for x in projected.bill.lines if x.start == new.valid_from]
    assert {x.unit_price for x in later} == {D("0.1675"), D("0.5467")}
    assert usage(projected) == D(300)


def test_projection_never_goes_below_what_was_used() -> None:
    """A heavy day counts in full even when it beats the average."""
    today = END
    readings = steady(START - ONE_DAY, today - ONE_DAY)
    readings[today] = simple(290 + 45)
    account = Account(contracts=[contract(START)], readings=readings)
    assert usage(account.projected_bill(today)) == D(335)


def test_projection_follows_recent_usage() -> None:
    """Usage from more than 30 days ago doesn't count."""
    today = date(2026, 12, 15)
    readings = steady(today - timedelta(days=31), today - ONE_DAY)
    readings = {day: simple(x[Period.SIMPLES] + 5000) for day, x in readings.items()}
    readings[date(2026, 6, 1)] = simple(0)
    account = Account(contracts=[contract(date(2026, 5, 30))], readings=readings)
    projected = account.projected_bill(today)
    assert usage(projected) == D(300)


def test_projection_needs_a_full_day() -> None:
    """One reading says nothing about how much is used."""
    account = Account(
        contracts=[contract(START)],
        readings={START - ONE_DAY: simple(0), START: simple(3)},
    )
    assert account.projected_bill(START) is None
    assert Account(contracts=[contract(START)], readings={}).projected_bill(END) is None


def test_last_bill_is_the_latest_closed_one() -> None:
    """On its closing day a bill is still the current one."""
    readings = steady(date(2026, 10, 29), END)
    account = Account(contracts=[contract(date(2026, 10, 30))], readings=readings)
    assert account.last_bill(END).end == date(2026, 11, 29)
    assert account.last_bill(END + ONE_DAY).end == END
    assert account.last_bill(date(2026, 11, 29)) is None
    assert account.bill_on(END).end == END
    assert account.bill_on(END + ONE_DAY) is None


def test_month_costs_the_same_as_a_bill_for_those_days() -> None:
    """The month isn't tied to when bills close."""
    readings = steady(date(2026, 11, 29), date(2026, 12, 31))
    account = Account(contracts=[contract(START)], readings=readings)
    month = account.month(date(2026, 12, 31))
    [calendar] = Account(
        contracts=[contract(date(2026, 12, 1), closing_day=31)], readings=readings
    ).bills()
    assert month.total == calendar.bill.total
    assert (month.start, month.through) == (date(2026, 12, 1), date(2026, 12, 31))
    assert (month.kwh, month.estimated) == (D(310), False)


def test_month_with_a_switch_has_one_month_of_fees() -> None:
    """Both suppliers' days count, but the monthly fees only once."""
    switch = date(2026, 12, 11)
    readings = steady(date(2026, 11, 29), date(2026, 12, 20))
    account = Account(contracts=[contract(START), contract(switch)], readings=readings)
    month = account.month(date(2026, 12, 20))
    lines = [line for bill in month.bills for line in bill.lines]
    cav = [x.quantity for x in lines if x.kind is LineKind.CAV]
    power = [x.quantity for x in lines if x.kind is LineKind.POWER]
    assert (month.kwh, cav, power) == (D(200), [D(1)], [D(10), D(10)])


def test_month_is_unknown_when_readings_start_during_it() -> None:
    """A partial month isn't shown as if it were the whole month."""
    readings = steady(date(2026, 12, 5), date(2026, 12, 20))
    account = Account(contracts=[contract(START)], readings=readings)
    assert account.month(date(2026, 12, 20)) is None
    assert account.month(date(2027, 1, 1)) is None


def test_energy_price_pays_more_vat_after_the_limit() -> None:
    """The bill's first 200 kWh pay 6% VAT, and IEC always pays 23%."""
    account = Account(
        contracts=[EDP], readings=steady(date(2025, 8, 29), date(2025, 9, 28))
    )
    # 0.1675 less 20%, plus VAT and 0.001 x 1.23 of IEC.
    assert account.energy_price(Period.SIMPLES, date(2025, 9, 28)) == D("0.16605")
    early = Account(
        contracts=[EDP], readings=steady(date(2025, 8, 29), date(2025, 9, 10))
    )
    assert early.energy_price(Period.SIMPLES, date(2025, 9, 10)) == D("0.14327")


def test_energy_price_by_counter() -> None:
    """Each counter gets the price of the period it belongs to."""
    today = START
    readings = {today - ONE_DAY: tri(0, 0, 0), today: tri(1, 1, 1)}
    prices = {Period.VAZIO: D("0.1"), Period.FORA_DE_VAZIO: D("0.2")}
    terms = replace(EDP_2026, energy_per_kwh=prices, energy_discount=D(0))
    account = Account(contracts=[contract(START, terms)], readings=readings)
    assert [
        account.energy_price(counter, today)
        for counter in (Period.VAZIO, Period.PONTA, Period.CHEIAS)
    ] == [D("0.10723"), D("0.21323"), D("0.21323")]


def test_energy_price_is_unknown_without_a_bill() -> None:
    """The VAT rate depends on usage, except when power is too high for 6%."""
    account = Account(contracts=[contract(START)], readings={})
    assert account.energy_price(Period.SIMPLES, START) is None
    assert account.energy_price(Period.SIMPLES, START - ONE_DAY) is None
    high = replace(EDP_2026, contracted_kva=D("10.35"), energy_discount=D(0))
    account = Account(contracts=[contract(START, high)], readings={})
    assert account.energy_price(Period.SIMPLES, START) == D("0.20676")


def test_power_price_follows_the_contract() -> None:
    """It needs no readings, and changes with the terms and the discounts."""
    changing = replace(
        contract(START),
        terms=[
            DatedTerms(
                valid_from=START, terms=EDP_2026, discount_until=date(2026, 12, 9)
            ),
            DatedTerms(valid_from=date(2026, 12, 20), terms=EDP_2025),
        ],
    )
    switched = contract(date(2027, 1, 1), GALP_2025)
    account = Account(contracts=[changing, switched], readings={})
    assert account.power_price(START - ONE_DAY) is None
    # 0.5203 less 20%, plus 23% VAT.
    assert account.power_price(START) == D("0.51198")
    assert account.power_price(date(2026, 12, 9)) == D("0.51198")
    assert account.power_price(date(2026, 12, 10)) == D("0.63997")
    assert account.power_price(date(2026, 12, 31)) == D("0.53795")
    assert account.power_price(date(2027, 1, 1)) == D("0.53874")


@pytest.mark.parametrize(
    ("discount", "expected"),
    # The network part costs 0.20 x 1.06 until the discount leaves less than that.
    [("0", "0.33500"), ("0.2", "0.26120"), ("0.5", "0.15900")],
)
def test_low_power_price_pays_less_vat(discount: str, expected: str) -> None:
    """Up to 3.45 kVA the network part of the price pays 6% VAT."""
    terms = replace(
        EDP_2026,
        contracted_kva=D("3.45"),
        power_per_day=D("0.30"),
        network_power_per_day=D("0.20"),
        power_discount=D(discount),
    )
    account = Account(contracts=[contract(START, terms)], readings={})
    assert account.power_price(START) == D(expected)


def test_invoice_ahead_of_the_meter() -> None:
    """After billing too much, the next bill only charges what goes beyond it."""
    first, closing = START - ONE_DAY, END
    invoice = Invoice(start=START, end=closing, counters=simple(330))
    readings = steady(first, date(2027, 1, 29))
    account = Account(
        contracts=[contract(START)], readings=readings, invoices=[invoice]
    )
    assert [usage(bill) for bill in account.bills()] == [D(330), D(280)]


def test_invoice_behind_the_meter() -> None:
    """What wasn't billed goes to the next bill."""
    invoice = Invoice(start=START, end=END, counters=simple(280))
    readings = steady(START - ONE_DAY, date(2027, 1, 29))
    account = Account(
        contracts=[contract(START)], readings=readings, invoices=[invoice]
    )
    assert [usage(bill) for bill in account.bills()] == [D(280), D(330)]


@pytest.mark.parametrize("typo", [2900, 29000])
def test_mistyped_invoice_counters_are_rejected(typo: int) -> None:
    """A wrong digit is far from what the meter showed around that day."""
    readings = {
        d: simple(x[Period.SIMPLES] + 5000) for d, x in steady(START, END).items()
    }
    invoice = Invoice(start=START, end=END - ONE_DAY, counters=simple(typo))
    with pytest.raises(AccountError) as error:
        Account(contracts=[contract(START)], readings=readings, invoices=[invoice])
    assert error.value.problem is Problem.INVOICE_COUNTERS
    assert error.value.day == invoice.end


def test_invoice_fees_can_be_corrected_one_at_a_time() -> None:
    """Fees that weren't corrected keep following the contract."""
    start, end = date(2026, 12, 10), END
    partial = replace(
        contract(start),
        cav_rule=FeeRule.SKIP_PARTIAL_FIRST_BILL,
        dgeg_rule=FeeRule.SKIP_PARTIAL_FIRST_BILL,
    )
    invoice = Invoice(start=start, end=end, dgeg_months=D(1))
    [bill] = Account(
        contracts=[partial],
        readings=steady(start - ONE_DAY, end),
        invoices=[invoice],
    ).bills()
    assert bill.bill.net_of(LineKind.CAV) == 0
    assert bill.bill.net_of(LineKind.DGEG) == D("0.07")


@pytest.mark.parametrize(
    ("billed", "expected"),
    [
        # 300 kWh were used, so the next bill's first 2 days were already paid.
        (330, [D(330), D(0), D(280)]),
        # The 10 kWh left out join the next bill's first 2 days.
        (290, [D(290), D(30), D(290)]),
    ],
)
def test_estimated_invoice_with_a_price_change(billed: int, expected: list[D]) -> None:
    """Splitting the next bill neither loses nor repeats usage."""
    change = date(2027, 1, 1)
    base = contract(START)
    changing = replace(
        base, terms=[*base.terms, DatedTerms(valid_from=change, terms=EDP_2025)]
    )
    readings = steady(START - ONE_DAY, date(2027, 1, 29))
    invoice = Invoice(start=START, end=END, counters=simple(billed))
    bills = Account(contracts=[changing], readings=readings, invoices=[invoice]).bills()
    lines = [x for bill in bills for x in bill.bill.lines if x.kind is LineKind.ENERGY]
    by_start = {day: D(0) for day in (START, END + ONE_DAY, change)}
    for line in lines:
        by_start[line.start] += line.quantity
    assert list(by_start.values()) == expected


def test_low_estimate_after_a_price_change() -> None:
    """What the invoice left out isn't billed before it either."""
    change = date(2026, 12, 28)
    base = contract(START)
    changing = replace(
        base, terms=[*base.terms, DatedTerms(valid_from=change, terms=EDP_2025)]
    )
    invoice = Invoice(start=START, end=END, counters=simple(250))
    [bill] = Account(
        contracts=[changing], readings=steady(START - ONE_DAY, END), invoices=[invoice]
    ).bills()
    assert usage(bill) == D(250)
