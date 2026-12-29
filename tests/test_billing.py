"""Check the rules that the real invoices don't cover."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from custom_components.fatura_da_eletricidade.billing import (
    Bill,
    Fees,
    LineKind,
    Period,
    Segment,
    Terms,
    calculate_bill,
)

START = date(2026, 3, 1)
REDUCED, STANDARD = D("0.06"), D("0.23")
SIMPLE = Terms(
    contracted_kva=D("5.75"),
    energy_per_kwh={Period.SIMPLES: D("0.15")},
    power_per_day=D("0.50"),
)


def segment(
    kwh: Mapping[Period, D] | int,
    *,
    start: date = START,
    days: int = 30,
    terms: Terms = SIMPLE,
) -> Segment:
    """Build a segment; a plain number is single-rate usage."""
    if isinstance(kwh, int):
        kwh = {Period.SIMPLES: D(kwh)}
    end = start + timedelta(days=days - 1)
    return Segment(start=start, end=end, kwh=kwh, terms=terms)


def energy(bill: Bill, vat_rate: D) -> dict[Period | None, D]:
    """Return the kWh of each period that pay a VAT rate."""
    return {
        line.period: line.quantity
        for line in bill.lines
        if line.kind is LineKind.ENERGY and line.vat_rate == vat_rate
    }


def test_erse_multi_period_example() -> None:
    """ERSE's guide: 252 + 98 kWh in 30 days share the limit as 144 + 56."""
    terms = replace(
        SIMPLE,
        energy_per_kwh={Period.FORA_DE_VAZIO: D("0.20"), Period.VAZIO: D("0.10")},
    )
    usage = {Period.FORA_DE_VAZIO: D(252), Period.VAZIO: D(98)}
    bill = calculate_bill([segment(usage, terms=terms)])

    assert energy(bill, REDUCED) == {Period.FORA_DE_VAZIO: D(144), Period.VAZIO: D(56)}
    assert energy(bill, STANDARD) == {Period.FORA_DE_VAZIO: D(108), Period.VAZIO: D(42)}


@pytest.mark.parametrize(
    ("days", "options", "expected"),
    [
        (42, {}, D(280)),  # ERSE's example.
        (30, {"large_family": True}, D(300)),
        (31, {}, D(207)),
        (31, {"whole_kwh_limit": False}, D("206.67")),
    ],
)
def test_reduced_vat_limit(days: int, options: dict[str, bool], expected: D) -> None:
    """The limit follows the days billed."""
    bill = calculate_bill([segment(500, days=days)], **options)
    assert energy(bill, REDUCED) == {Period.SIMPLES: expected}
    assert energy(bill, STANDARD) == {Period.SIMPLES: 500 - expected}


def test_usage_below_the_limit_only_pays_reduced_vat() -> None:
    """There is no standard rate line when the limit isn't reached."""
    bill = calculate_bill([segment(150)])
    assert energy(bill, REDUCED) == {Period.SIMPLES: D(150)}
    assert energy(bill, STANDARD) == {}


@pytest.mark.parametrize(("kva", "reduced"), [("6.9", D(200)), ("10.35", None)])
def test_reduced_vat_depends_on_contracted_power(kva: str, reduced: D | None) -> None:
    """Above 6.9 kVA all usage pays standard VAT, even for large families."""
    terms = replace(SIMPLE, contracted_kva=D(kva))
    bill = calculate_bill([segment(500, terms=terms)], large_family=reduced is None)
    assert energy(bill, REDUCED).get(Period.SIMPLES) == reduced


def test_low_power_pays_reduced_vat_on_network_access() -> None:
    """Up to 3.45 kVA, only the supplier's part of power pays standard VAT."""
    terms = replace(
        SIMPLE,
        contracted_kva=D("3.45"),
        network_power_per_day=D("0.20"),
        power_discount=D("0.1"),
    )
    bill = calculate_bill([segment(100, terms=terms)])
    power = {
        line.vat_rate: line.net for line in bill.lines if line.kind is LineKind.POWER
    }
    # 30 x 0.50 less 10% is 13.50, of which 30 x 0.20 is network access.
    assert power == {REDUCED: D("6.00"), STANDARD: D("7.50")}


def test_low_power_needs_the_network_price() -> None:
    """Guessing the split would give a wrong bill."""
    terms = replace(SIMPLE, contracted_kva=D("3.45"))
    with pytest.raises(ValueError, match="network access price"):
        calculate_bill([segment(100, terms=terms)])


def test_price_change_only_affects_later_usage() -> None:
    """Each segment keeps its own price and its own share of the VAT limit."""
    new_terms = replace(SIMPLE, energy_per_kwh={Period.SIMPLES: D("0.30")})
    first = segment(100, days=15)
    second = segment(200, start=START + timedelta(days=15), days=15, terms=new_terms)
    bill = calculate_bill([first, second])

    lines = [line for line in bill.lines if line.kind is LineKind.ENERGY]
    assert [(line.quantity, line.net, line.vat_rate) for line in lines] == [
        (D(100), D("15.00"), REDUCED),
        (D(100), D("30.00"), REDUCED),
        (D(100), D("30.00"), STANDARD),
    ]
    # Fees and taxes are charged once for the whole bill.
    iec = [line.quantity for line in bill.lines if line.kind is LineKind.IEC]
    cav = [line.quantity for line in bill.lines if line.kind is LineKind.CAV]
    assert (iec, cav) == ([D(300)], [D(1)])


def test_discount_is_taken_from_the_rounded_value() -> None:
    """Invoices round 1.005 to 1.01, take 0.10 off and charge 0.91, not 0.90."""
    terms = replace(
        SIMPLE,
        energy_per_kwh={Period.SIMPLES: D("0.1005")},
        energy_discount=D("0.1"),
    )
    bill = calculate_bill([segment(10, terms=terms)])
    assert bill.lines[0].net == D("0.91")


def test_no_usage_still_pays_power_and_fees() -> None:
    """An empty house still gets a bill."""
    bill = calculate_bill([segment(0)])
    assert {line.kind for line in bill.lines} == {
        LineKind.POWER,
        LineKind.DGEG,
        LineKind.CAV,
    }
    # 15.00 + 0.07 with 23% VAT, and 2.85 with 6%.
    assert bill.total == D("21.56")


def test_fees_can_be_left_out() -> None:
    """Some suppliers skip the monthly fees on partial bills."""
    bill = calculate_bill([segment(100)], fees=Fees(cav_months=(), dgeg_months=D(0)))
    kinds = {line.kind for line in bill.lines}
    assert kinds == {LineKind.ENERGY, LineKind.POWER, LineKind.IEC}


@pytest.mark.parametrize("offset", [29, 31])
def test_segments_must_be_consecutive(offset: int) -> None:
    """Overlaps and gaps would bill days twice or not at all."""
    later = segment(100, start=START + timedelta(days=offset))
    with pytest.raises(ValueError, match="consecutive"):
        calculate_bill([segment(100), later])


def test_rejects_invalid_input() -> None:
    """Bad input fails instead of giving a plausible bill."""
    with pytest.raises(ValueError, match="at least one segment"):
        calculate_bill([])
    with pytest.raises(ValueError, match="before it starts"):
        segment(100, days=0)
    with pytest.raises(ValueError, match="negative"):
        segment(-1)
    with pytest.raises(ValueError, match="same tariff periods"):
        segment({Period.VAZIO: D(100)})
    with pytest.raises(ValueError, match="No tax rules"):
        calculate_bill([segment(100, start=date(2024, 12, 1))])
