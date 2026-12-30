"""Check indexed tariffs against the formulas and figures suppliers publish."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from custom_components.fatura_da_eletricidade.account import (
    Account,
    AccountError,
    Contract,
    DatedTerms,
    Problem,
)
from custom_components.fatura_da_eletricidade.billing import (
    Index,
    IndexKind,
    LineKind,
    Period,
    Terms,
)
from custom_components.fatura_da_eletricidade.market import (
    Market,
    MissingLossesError,
    load_losses,
    quarter_of,
)
from custom_components.fatura_da_eletricidade.readings import _spread

from .test_account import contract, simple, tri, usage
from .test_figures import steady

LISBON = ZoneInfo("Europe/Lisbon")
ONE_DAY = timedelta(days=1)
START, END = date(2026, 11, 30), date(2026, 12, 29)
LOSSES = {year: load_losses(year) for year in (2026, 2027)}


def quarter(day: date, hour: int = 0, minute: int = 0) -> int:
    """Return a quarter hour in Lisbon."""
    return quarter_of(
        datetime(day.year, day.month, day.day, hour, minute, 0, 0, LISBON)
    )


def market(now: int, omie: float = 0.1) -> Market:
    """Return a market with the same price since the bill started."""
    first = quarter(START - 40 * ONE_DAY)
    prices = dict.fromkeys(range(first, quarter(END + 40 * ONE_DAY)), omie)
    return Market(timezone=LISBON, now=now, prices=prices, losses=LOSSES)


def indexed(
    kind: IndexKind = IndexKind.QUARTER_HOUR,
    *,
    margin: str = "0",
    losses: str | None = "0",
    fixed: str = "0",
) -> Terms:
    """Return the terms of an indexed tariff."""
    return Terms(
        contracted_kva=D("5.75"),
        energy_per_kwh={Period.SIMPLES: D(fixed)},
        power_per_day=D("0.3"),
        index=Index(
            kind=kind, margin=D(margin), losses=None if losses is None else D(losses)
        ),
    )


def account(terms: Terms, data: Market | None, through: date, kwh: int = 10) -> Account:
    """Return an account with the same usage every day."""
    readings = steady(START - ONE_DAY, through, kwh)
    return Account(contracts=[contract(START, terms)], readings=readings, market=data)


def energy_price(bill_account: Account, day: date) -> D:
    """Return the price before VAT of the energy on the bill for a day."""
    lines = bill_account.bill_on(day).bill.lines
    [price] = {x.unit_price for x in lines if x.kind is LineKind.ENERGY}
    return price


def test_loss_profiles_cover_whole_years() -> None:
    """There is one value per quarter hour, close to the 15% suppliers mention."""
    for year, losses in LOSSES.items():
        assert len(losses) == quarter(date(year + 1, 1, 1)) - quarter(date(year, 1, 1))
        assert 0.15 < sum(losses) / len(losses) < 0.16
        assert min(losses) > 0.1 and max(losses) < 0.25
    assert load_losses(2020) is None


def test_quarter_hour_formula_matches_an_independent_calculation() -> None:
    """Galp's tariff on 26 October 2026, after the clocks changed.

    OMIE was 226.98 EUR/MWh at midnight and 225.10 at 0:45, losses are the
    published profile, 0.0191 is Galp's margin and 0.0607 the network price.
    """
    day = date(2026, 10, 26)
    data = Market(timezone=LISBON, now=quarter(day), losses=LOSSES)
    data.prices = {quarter(day): 0.22698, quarter(day, 0, 45): 0.2251}
    index = indexed(margin="0.0191", losses=None).index
    # The published totals include 0.001 of IEC.
    assert data.current(index) + D("0.0607") == pytest.approx(D("0.339947"), abs=1e-6)
    data.now = quarter(day, 0, 45)
    assert data.current(index) + D("0.0607") == pytest.approx(D("0.336782"), abs=1e-6)


def test_cooperative_example() -> None:
    """Coopérnico's sheet: ((0.07025 + 0.009) x 1.15) + 0.0607 = 0.1518."""
    terms = indexed(margin="0.009", losses="0.15", fixed="0.0607")
    bills = account(terms, market(quarter(END, 23, 45), 0.07025), END)
    assert energy_price(bills, END).quantize(D("0.0001")) == D("0.1518")


def test_average_formula() -> None:
    """Goldenergy's sheet: ((Pomie x (1 + Perdas) + QTarifa + CG) + TEPA) x kWh.

    The average is over the days billed, whenever the energy was used.
    """
    data = market(quarter(END, 23, 45))
    for q in range(quarter(date(2026, 12, 15)), quarter(END + ONE_DAY)):
        data.prices[q] = 0.2
    # A price outside the bill doesn't count.
    data.prices[quarter(END + ONE_DAY)] = 50
    fixed = D("0.02425") + D("0.03") + D("0.0607")
    terms = indexed(IndexKind.AVERAGE, losses="0.15", fixed=str(fixed))
    bills = account(terms, data, END)
    assert energy_price(bills, END) == D("0.15") * D("1.15") + fixed
    # The same with a change of the other costs in the middle of the bill.
    change = DatedTerms(
        valid_from=date(2026, 12, 20),
        terms=indexed(IndexKind.AVERAGE, losses="0.15", fixed="0.1"),
    )
    base = contract(START, terms)
    [bill] = Account(
        contracts=[replace(base, terms=[*base.terms, change])],
        readings=steady(START - ONE_DAY, END),
        market=data,
    ).bills()
    prices = {x.unit_price for x in bill.bill.lines if x.kind is LineKind.ENERGY}
    assert prices == {D("0.1725") + fixed, D("0.2725")}


def test_average_uses_the_loss_profile() -> None:
    """Without a percentage, losses are the average for the days billed."""
    data = market(quarter(END, 23, 45))
    index = indexed(IndexKind.AVERAGE, losses=None).index
    year = quarter(date(2026, 1, 1))
    days = LOSSES[2026][quarter(START) - year : quarter(END + ONE_DAY) - year]
    expected = 0.1 * (1 + sum(days) / len(days))
    assert float(data.average(START, END, index).price) == pytest.approx(expected)


def test_quarter_hours_are_weighted_by_usage() -> None:
    """Using energy when it is cheap makes the bill cheaper."""
    data = market(quarter(END, 23, 45))
    days = [START + ONE_DAY * n for n in range(30)]
    for day in days:
        # 40 cents until noon, 10 afterwards.
        for q in range(quarter(day), quarter(day, 12)):
            data.prices[q] = 0.4
        data.usage[day] = {
            Period.SIMPLES: [0.1] * 24 + [0.0] * 24 + [0.3] * 24 + [0] * 24
        }
    bills = account(indexed(), data, END)
    [bill] = bills.bills()
    assert energy_price(bills, END) == D("0.175")
    assert not bill.estimated

    # Without the details, usage is taken as even and the bill says so.
    data.usage = {}
    [bill] = bills.bills()
    assert energy_price(bills, END) == D("0.25")
    assert bill.estimated


def test_days_are_weighted_by_the_meter() -> None:
    """A day with more usage counts more, by what the meter's counters say."""
    data = market(quarter(START + ONE_DAY, 23, 45))
    for q in data.quarters(START + ONE_DAY):
        data.prices[q] = 0.3
    readings = {
        START - ONE_DAY: simple(0),
        START: simple(30),
        START + ONE_DAY: simple(40),
    }
    bills = Account(
        contracts=[contract(START, indexed())], readings=readings, market=data
    )
    assert energy_price(bills, START) == D("0.15")


def test_each_period_has_its_own_price() -> None:
    """With three rates, each counter pays for the hours it was counting."""
    data = market(quarter(START, 23, 45))
    for q in range(quarter(START), quarter(START, 8)):
        data.prices[q] = 0.05
    data.usage[START] = {
        Period.VAZIO: [0.1] * 32 + [0] * 64,
        Period.PONTA: [0] * 48 + [0.1] * 48,
        Period.CHEIAS: [0] * 48 + [0.1] * 48,
    }
    terms = replace(
        indexed(), energy_per_kwh=tri("0.01", "0.2", "0.04"), power_per_day=D(0)
    )
    bills = Account(
        contracts=[contract(START, terms)],
        readings={START - ONE_DAY: tri(0, 0, 0), START: tri(3, 5, 5)},
        market=data,
    )
    prices = {
        x.period: x.unit_price
        for x in bills.bill_on(START).bill.lines
        if x.kind is LineKind.ENERGY
    }
    assert prices == {
        Period.VAZIO: D("0.06"),
        Period.PONTA: D("0.3"),
        Period.CHEIAS: D("0.14"),
    }


def test_clock_changes() -> None:
    """The days when clocks change have 23 or 25 hours, like the loss profile."""
    data = market(quarter(END))
    assert len(data.quarters(date(2027, 3, 28))) == 92
    assert len(data.quarters(date(2026, 10, 25))) == 100
    assert len(data.quarters(date(2026, 10, 26))) == 96


def test_today_counts_until_now() -> None:
    """Prices for later today are known, but nothing was used at them yet."""
    data = market(quarter(START, 11, 45))
    for q in range(quarter(START, 12), quarter(START + ONE_DAY)):
        data.prices[q] = 5
    bills = account(indexed(), data, START)
    assert energy_price(bills, START) == D("0.1")
    average = account(indexed(IndexKind.AVERAGE), data, START)
    assert energy_price(average, START) == D("0.1")


@pytest.mark.parametrize("kind", IndexKind)
def test_missing_prices(kind: IndexKind) -> None:
    """A few missing prices make an estimate; many leave the bill unknown."""
    data = market(quarter(END, 23, 45))
    bills = account(indexed(kind), data, END)
    for q in data.quarters(date(2026, 12, 5)):
        del data.prices[q]
    [bill] = bills.bills()
    assert bill.estimated and usage(bill) == 300
    assert energy_price(bills, END) == D("0.1")
    for day in range(6, 12):
        for q in data.quarters(date(2026, 12, day)):
            del data.prices[q]
    assert bills.bills() == []
    assert bills.bill_on(END) is bills.projected_bill(END) is None
    assert bills.month(END) is None
    assert account(indexed(kind), None, END).bills() == []


@pytest.mark.parametrize("kind", IndexKind)
def test_projection_keeps_the_price_so_far(kind: IndexKind) -> None:
    """Prices for the next weeks don't exist, so they are taken as the same."""
    today = date(2026, 12, 15)
    data = market(quarter(today, 23, 45))
    for q in range(data.now + 1, quarter(END + ONE_DAY)):
        data.prices.pop(q)
    projected = account(indexed(kind), data, today).projected_bill(today)
    assert usage(projected) == 300
    assert {
        x.unit_price for x in projected.bill.lines if x.kind is LineKind.ENERGY
    } == {D("0.1")}


def test_projection_with_an_index_that_starts_later() -> None:
    """An indexed price that hasn't started yet uses the last weeks' market."""
    today, change = date(2026, 12, 15), date(2026, 12, 20)
    data = market(quarter(today, 23, 45), 0.12)
    base = contract(START)
    later = DatedTerms(valid_from=change, terms=indexed(fixed="0.05"))
    projected = Account(
        contracts=[replace(base, terms=[*base.terms, later])],
        readings=steady(START - ONE_DAY, today),
        market=data,
    ).projected_bill(today)
    prices = {
        x.start: x.unit_price for x in projected.bill.lines if x.kind is LineKind.ENERGY
    }
    assert prices == {START: D("0.1671"), change: D("0.17")}


@pytest.mark.parametrize(
    ("kind", "expected"),
    # 0.3 now or 0.12 on average, plus 0.05, with 6% VAT and IEC.
    [(IndexKind.QUARTER_HOUR, "0.37223"), (IndexKind.AVERAGE, "0.18143")],
)
def test_energy_price_now(kind: IndexKind, expected: str) -> None:
    """The price for the Energy dashboard follows the market."""
    data = market(quarter(START, 2, 15))
    data.prices[data.now] = 0.3
    data.prices[data.now + 1] = 9
    bills = account(indexed(kind, fixed="0.05"), data, START)
    assert bills.energy_price(Period.SIMPLES, START) == D(expected)
    data.prices = {}
    assert bills.energy_price(Period.SIMPLES, START) is None


def test_missing_loss_profile() -> None:
    """A year without a profile is an error, not a bill without losses."""
    data = market(quarter(END, 23, 45))
    data.losses = {2027: LOSSES[2027]}
    with pytest.raises(MissingLossesError):
        data.current(indexed(losses=None).index)
    for kind in IndexKind:
        with pytest.raises(AccountError) as error:
            account(indexed(kind, losses=None), data, END).bills()
        assert error.value.problem is Problem.LOSSES_MISSING
        assert account(indexed(kind, losses="0.15"), data, END).bills()


def test_switch_between_fixed_and_indexed() -> None:
    """Fixed bills don't need the market."""
    switch = date(2026, 12, 10)
    bills = Account(
        contracts=[
            contract(START),
            Contract(
                supplier="Indexed",
                start=switch,
                closing_day=29,
                terms=[DatedTerms(valid_from=switch, terms=indexed())],
            ),
        ],
        readings=steady(START - ONE_DAY, END),
    )
    assert [bill.start for bill in bills.bills()] == [START]


def test_gaps_in_the_details() -> None:
    """Incomplete details never look like exact figures."""
    data = market(quarter(END, 23, 45))
    for day in (START + ONE_DAY * n for n in range(30)):
        data.usage[day] = {Period.SIMPLES: [0.1] * 96}
    bills = account(indexed(), data, END)
    assert not bills.bill_on(END).estimated

    # Half a day without prices is the same as not knowing that day.
    index = indexed().index
    quarters = data.quarters(START)
    for q in quarters[:48]:
        del data.prices[q]
    assert data.day(START, Period.SIMPLES, index) is None
    assert bills.bill_on(END).estimated

    # The meter counted energy that the details don't have.
    data.usage[END] = {Period.SIMPLES: [0] * 96}
    price = data.day(END, Period.SIMPLES, index)
    assert (price.price, price.estimated) == (D("0.1"), True)


def test_average_price_now_with_high_power() -> None:
    """Above 6.9 kVA the VAT doesn't depend on usage, but the average does."""
    terms = replace(indexed(IndexKind.AVERAGE), contracted_kva=D("10.35"))
    bills = account(terms, market(quarter(START, 12)), START)
    assert bills.energy_price(Period.SIMPLES, START) == D("0.12423")


def test_wrong_values_are_not_usage() -> None:
    """A counter that shows zero for a moment isn't thousands of kWh."""
    assert _spread({0: 5000.0, 2: 5001.0, 3: 0.0, 4: 5001.5}) == {
        0: 0.5,
        1: 0.5,
        2: 0,
        3: 0,
    }
