"""Check the calculator against real invoices.

Only amounts, dates and prices are kept here: never add personal data.
"""

from dataclasses import dataclass
from datetime import date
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

GALP_2025 = Terms(
    contracted_kva=D("5.75"),
    energy_per_kwh={Period.SIMPLES: D("0.1499")},
    power_per_day=D("0.438"),
)
EDP_2025 = Terms(
    contracted_kva=D("5.75"),
    energy_per_kwh={Period.SIMPLES: D("0.1675")},
    power_per_day=D("0.5467"),
    energy_discount=D("0.2"),
    power_discount=D("0.2"),
)
EDP_2026 = Terms(
    contracted_kva=D("5.75"),
    energy_per_kwh={Period.SIMPLES: D("0.1671")},
    power_per_day=D("0.5203"),
    energy_discount=D("0.2"),
    power_discount=D("0.2"),
)


@dataclass(frozen=True, kw_only=True)
class Invoice:
    """An invoice's inputs and the amounts printed on it."""

    start: date
    end: date
    kwh: D
    terms: Terms
    fees: Fees
    energy: list[tuple[D, D]]
    power: D
    net: D
    vat: D
    total: D

    def calculate(self) -> Bill:
        """Calculate the same bill."""
        return calculate_bill(
            [
                Segment(
                    start=self.start,
                    end=self.end,
                    kwh={Period.SIMPLES: self.kwh},
                    terms=self.terms,
                )
            ],
            fees=self.fees,
        )


INVOICES = {
    # The last Galp bill before switching to EDP.
    "galp-2025-07": Invoice(
        start=date(2025, 6, 30),
        end=date(2025, 7, 5),
        kwh=D(111),
        terms=GALP_2025,
        fees=Fees(cav_months=(D("0.8"), D("0.16"))),
        energy=[(D(40), D("6.00")), (D(71), D("10.64"))],
        power=D("2.63"),
        net=D("22.19"),
        vat=D("3.61"),
        total=D("25.80"),
    ),
    # The first EDP bill, which charged neither the CAV nor the DGEG fee.
    "edp-2025-07": Invoice(
        start=date(2025, 7, 6),
        end=date(2025, 7, 29),
        kwh=D(312),
        terms=EDP_2025,
        fees=Fees(cav_months=(), dgeg_months=D(0)),
        energy=[(D(160), D("21.44")), (D(152), D("20.37"))],
        power=D("10.50"),
        net=D("52.62"),
        vat=D("8.46"),
        total=D("61.08"),
    ),
    "edp-2025-08": Invoice(
        start=date(2025, 7, 30),
        end=date(2025, 8, 29),
        kwh=D(384),
        terms=EDP_2025,
        fees=Fees(cav_on_own_invoice=True),
        energy=[(D(207), D("27.74")), (D(177), D("23.72"))],
        power=D("13.56"),
        net=D("68.32"),
        vat=D("10.51"),
        total=D("78.83"),
    ),
    "edp-2026-11": Invoice(
        start=date(2026, 10, 30),
        end=date(2026, 11, 29),
        kwh=D(490),
        terms=EDP_2026,
        fees=Fees(cav_on_own_invoice=True),
        energy=[(D(207), D("27.67")), (D(283), D("37.83"))],
        power=D("12.90"),
        net=D("81.81"),
        vat=D("13.62"),
        total=D("95.43"),
    ),
}

# EDP printed 11.79 for (50.73 x 23%) + (0.56 x 23%), which is 11.7967.
VAT_DIFFERENCE = {"edp-2026-11": D("0.01")}


@pytest.mark.parametrize("name", INVOICES)
def test_matches_invoice(name: str) -> None:
    """Every line matches, and so do the totals apart from one known cent."""
    invoice = INVOICES[name]
    difference = VAT_DIFFERENCE.get(name, D(0))
    bill = invoice.calculate()

    energy = [
        (line.quantity, line.net) for line in bill.lines if line.kind is LineKind.ENERGY
    ]
    power = [line.net for line in bill.lines if line.kind is LineKind.POWER]
    assert energy == invoice.energy
    assert power == [invoice.power]
    assert bill.net == invoice.net
    assert bill.vat == invoice.vat + difference
    assert bill.total == invoice.total + difference
