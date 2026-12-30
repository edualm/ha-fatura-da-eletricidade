"""Constants for Fatura da Eletricidade."""

from __future__ import annotations

from enum import StrEnum

from .account import FeeRule
from .billing import IndexKind, Period

DOMAIN = "fatura_da_eletricidade"

SUBENTRY_CONTRACT = "contract"
SUBENTRY_PRICES = "prices"
SUBENTRY_INVOICE = "invoice"
SUBENTRY_METER_CHANGE = "meter_change"

CONF_METER = "meter"
CONF_SENSORS = "sensors"
CONF_LARGE_FAMILY = "large_family"
CONF_HISTORY_FROM = "history_from"

CONF_SUPPLIER = "supplier"
CONF_START = "start"
CONF_CLOSING_DAY = "closing_day"
CONF_CAV_RULE = "cav_rule"
CONF_DGEG_RULE = "dgeg_rule"
CONF_CAV_ON_OWN_INVOICE = "cav_on_own_invoice"
CONF_WHOLE_KWH_LIMIT = "whole_kwh_limit"

CONF_CONTRACT = "contract"
CONF_VALID_FROM = "valid_from"
CONF_CONTRACTED_KVA = "contracted_kva"
CONF_TARIFF = "tariff"
CONF_PRICING = "pricing"
CONF_INDEX_MARGIN = "index_margin"
CONF_INDEX_LOSSES = "index_losses"
CONF_INDEX_OTHER_COSTS = "index_other_costs"
CONF_POWER_PER_DAY = "power_per_day"
CONF_NETWORK_POWER_PER_DAY = "network_power_per_day"
CONF_ENERGY_DISCOUNT = "energy_discount"
CONF_POWER_DISCOUNT = "power_discount"
CONF_DISCOUNT_UNTIL = "discount_until"

CONF_END = "end"
CONF_TOTAL = "total"
CONF_CAV_MONTHS = "cav_months"
CONF_DGEG_MONTHS = "dgeg_months"

CONF_DAY = "day"


class Schedule(StrEnum):
    """How a meter or a tariff divides the day."""

    SIMPLES = "simples"
    BI_HORARIO = "bi_horario"
    TRI_HORARIO = "tri_horario"


PERIODS: dict[str, tuple[Period, ...]] = {
    Schedule.SIMPLES: (Period.SIMPLES,),
    Schedule.BI_HORARIO: (Period.VAZIO, Period.FORA_DE_VAZIO),
    Schedule.TRI_HORARIO: (Period.VAZIO, Period.PONTA, Period.CHEIAS),
}
# The tariffs each meter has enough counters for.
TARIFFS: dict[str, tuple[Schedule, ...]] = {
    Schedule.SIMPLES: (Schedule.SIMPLES,),
    Schedule.BI_HORARIO: (Schedule.SIMPLES, Schedule.BI_HORARIO),
    Schedule.TRI_HORARIO: tuple(Schedule),
}
PRICING_FIXED = "fixed"
PRICINGS = (PRICING_FIXED, *(kind.value for kind in IndexKind))
# Contracted power that can be ordered at normal low voltage.
CONTRACTED_KVA = (
    "1.15",
    "2.3",
    "3.45",
    "4.6",
    "5.75",
    "6.9",
    "10.35",
    "13.8",
    "17.25",
    "20.7",
    "27.6",
    "34.5",
    "41.4",
)

# How suppliers were seen to bill their fees, on real invoices.
DEFAULT_FEES = {
    CONF_CAV_RULE: FeeRule.PER_BILL.value,
    CONF_DGEG_RULE: FeeRule.PER_BILL.value,
    CONF_CAV_ON_OWN_INVOICE: False,
    CONF_WHOLE_KWH_LIMIT: True,
}
SUPPLIER_FEES = {
    "EDP Comercial": DEFAULT_FEES
    | {
        CONF_CAV_RULE: FeeRule.SKIP_PARTIAL_FIRST_BILL.value,
        CONF_DGEG_RULE: FeeRule.SKIP_PARTIAL_FIRST_BILL.value,
        CONF_CAV_ON_OWN_INVOICE: True,
    },
    "Galp": DEFAULT_FEES | {CONF_CAV_RULE: FeeRule.BY_DAY.value},
}
SUPPLIERS = (
    "Coopérnico",
    "EDP Comercial",
    "Endesa",
    "G9",
    "Galp",
    "Goldenergy",
    "Iberdrola",
    "LUZiGÁS",
    "MEO Energia",
    "Plenitude",
    "Repsol",
    "SU Eletricidade",
)


def counter_key(period: Period) -> str:
    """Return the form field for a counter."""
    return f"counter_{period}"


def old_counter_key(period: Period) -> str:
    """Return the form field for what a meter showed when it was removed."""
    return f"old_counter_{period}"


def new_counter_key(period: Period) -> str:
    """Return the form field for what a meter showed when it was installed."""
    return f"new_counter_{period}"


def network_price_key(period: Period) -> str:
    """Return the form field for a period's network access price."""
    return f"network_price_{period}"


def price_key(period: Period) -> str:
    """Return the form field for a period's energy price."""
    return f"price_{period}"
