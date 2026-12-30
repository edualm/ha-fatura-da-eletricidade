"""Check how saved data becomes an account, and how history fits the readings."""

from datetime import date, timedelta
from decimal import Decimal as D

from custom_components.fatura_da_eletricidade.billing import LineKind
from custom_components.fatura_da_eletricidade.const import DEFAULT_FEES
from custom_components.fatura_da_eletricidade.readings import merge_history
from custom_components.fatura_da_eletricidade.records import (
    Record,
    build_account,
    prices_on,
)

from .test_account import simple
from .test_figures import steady

FIRST = date(2026, 3, 29)
OLD = Record(
    record_id="old",
    kind="contract",
    data=DEFAULT_FEES
    | {
        "supplier": "Old",
        "start": "2026-01-01",
        "closing_day": 29,
        "contracted_kva": "5.75",
        "tariff": "simples",
        "price_simples": 0.1,
        "power_per_day": 1,
        "power_discount": 50,
        "discount_until": "2026-04-09",
    },
)
NEW = Record(
    record_id="new",
    kind="contract",
    data={**OLD.data, "supplier": "New", "start": "2026-04-20", "power_per_day": 3},
)
CHANGE = Record(
    record_id="change",
    kind="prices",
    data={
        **OLD.data,
        "contract": "old",
        "valid_from": "2026-04-25",
        "power_per_day": 9,
    },
)


def power_prices(records: list[Record]) -> list[tuple[str, D, D]]:
    """Return the first day, unit price and amount of each power line."""
    account = build_account({}, records, steady(FIRST, date(2026, 5, 29)))
    return [
        (line.start.isoformat(), line.unit_price, line.net)
        for bill in account.bills()
        for line in bill.bill.lines
        if line.kind is LineKind.POWER
    ]


def test_discount_end_is_saved() -> None:
    """The discount covers the first 11 days only."""
    assert power_prices([OLD])[:2] == [
        ("2026-03-30", D(1), D("5.50")),
        ("2026-04-10", D(1), D("20.00")),
    ]


def test_prices_stay_with_their_contract() -> None:
    """A price change the old supplier announced doesn't follow to the new one."""
    without_switch = [price for _, price, _ in power_prices([OLD, CHANGE])]
    assert D(9) in without_switch
    after_switch = [price for _, price, _ in power_prices([OLD, CHANGE, NEW])]
    assert D(9) not in after_switch and D(3) in after_switch

    later = date(2026, 5, 1)
    assert prices_on([OLD, CHANGE], later) == CHANGE.data
    assert prices_on([OLD, CHANGE, NEW], later) == NEW.data
    assert prices_on([OLD, CHANGE, NEW], date(2025, 12, 31)) is None


def test_large_family_is_saved() -> None:
    """The setting raises the usage with reduced VAT."""
    readings = steady(FIRST, date(2026, 4, 29), kwh=20)
    [normal], [large] = (
        build_account({"large_family": large}, [OLD], readings).bills()
        for large in (False, True)
    )
    assert large.bill.net == normal.bill.net
    assert large.bill.vat < normal.bill.vat


def test_history_fits_between_readings() -> None:
    """Values that disagree with a reading on either side are left out."""
    start = date(2026, 4, 1)
    readings = {start: simple(100), start + timedelta(days=4): simple(140)}
    history = {
        start - timedelta(days=1): simple(90),
        start: simple(55),
        start + timedelta(days=1): simple(80),
        start + timedelta(days=2): simple(120),
        start + timedelta(days=3): simple(150),
    }
    assert merge_history(readings, history) == {
        start - timedelta(days=1): simple(90),
        start: simple(100),
        start + timedelta(days=2): simple(120),
        start + timedelta(days=4): simple(140),
    }
