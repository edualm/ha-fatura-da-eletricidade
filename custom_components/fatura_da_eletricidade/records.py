"""Turn what the setup screens save into the data bills are worked out from.

This module has no Home Assistant dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from .account import (
    Account,
    Contract,
    Counters,
    DatedTerms,
    FeeRule,
    Invoice,
    MeterChange,
)
from .billing import ZERO, Index, IndexKind, Period, Terms
from .const import (
    CONF_CAV_MONTHS,
    CONF_CAV_ON_OWN_INVOICE,
    CONF_CAV_RULE,
    CONF_CLOSING_DAY,
    CONF_CONTRACT,
    CONF_CONTRACTED_KVA,
    CONF_DAY,
    CONF_DGEG_MONTHS,
    CONF_DGEG_RULE,
    CONF_DISCOUNT_UNTIL,
    CONF_END,
    CONF_ENERGY_DISCOUNT,
    CONF_INDEX_LOSSES,
    CONF_INDEX_MARGIN,
    CONF_INDEX_OTHER_COSTS,
    CONF_LARGE_FAMILY,
    CONF_NETWORK_POWER_PER_DAY,
    CONF_POWER_DISCOUNT,
    CONF_POWER_PER_DAY,
    CONF_PRICING,
    CONF_START,
    CONF_SUPPLIER,
    CONF_TARIFF,
    CONF_TOTAL,
    CONF_VALID_FROM,
    CONF_WHOLE_KWH_LIMIT,
    PERIODS,
    PRICING_FIXED,
    SUBENTRY_CONTRACT,
    SUBENTRY_INVOICE,
    SUBENTRY_METER_CHANGE,
    SUBENTRY_PRICES,
    counter_key,
    network_price_key,
    new_counter_key,
    old_counter_key,
    price_key,
)
from .market import Market


@dataclass(frozen=True, kw_only=True)
class Record:
    """A contract, prices, an invoice or a new meter, as it was saved."""

    record_id: str
    kind: str
    data: Mapping[str, Any]


def to_decimal(value: float | str) -> Decimal:
    """Convert a number from a form without picking up binary digits."""
    return Decimal(str(value))


def build_account(
    settings: Mapping[str, Any],
    records: Iterable[Record],
    readings: Mapping[date, Counters],
    market: Market | None = None,
) -> Account:
    """Put everything together. Raises AccountError if it doesn't fit."""
    records = list(records)
    return Account(
        contracts=[
            _contract(record, records)
            for record in records
            if record.kind == SUBENTRY_CONTRACT
        ],
        invoices=[
            _invoice(record.data)
            for record in records
            if record.kind == SUBENTRY_INVOICE
        ],
        meter_changes=meter_changes(records),
        readings=readings,
        large_family=settings.get(CONF_LARGE_FAMILY, False),
        market=market,
    )


def meter_changes(records: Iterable[Record]) -> list[MeterChange]:
    """Return when the meter was replaced, oldest first."""
    return sorted(
        (
            MeterChange(
                day=date.fromisoformat(record.data[CONF_DAY]),
                old=counters_from(record.data, old_counter_key),
                new=counters_from(record.data, new_counter_key),
            )
            for record in records
            if record.kind == SUBENTRY_METER_CHANGE
        ),
        key=lambda change: change.day,
    )


def is_indexed(data: Mapping[str, Any]) -> bool:
    """Return whether prices follow the market."""
    return data.get(CONF_PRICING, PRICING_FIXED) != PRICING_FIXED


def indexed_since(records: Iterable[Record]) -> date | None:
    """Return the first day with an indexed tariff, if there is any."""
    return min(
        (
            date.fromisoformat(
                record.data.get(CONF_VALID_FROM) or record.data[CONF_START]
            )
            for record in records
            if record.kind in (SUBENTRY_CONTRACT, SUBENTRY_PRICES)
            and is_indexed(record.data)
        ),
        default=None,
    )


def contract_on(records: Iterable[Record], day: date) -> Record | None:
    """Return the contract in force on a day."""
    started = [
        record
        for record in records
        if record.kind == SUBENTRY_CONTRACT
        and date.fromisoformat(record.data[CONF_START]) <= day
    ]
    return max(started, key=lambda record: record.data[CONF_START], default=None)


def prices_on(records: Iterable[Record], day: date) -> Mapping[str, Any] | None:
    """Return the saved prices in force on a day, whichever screen they came from."""
    records = list(records)
    contract = contract_on(records, day)
    if contract is None:
        return None
    later = [
        record.data
        for record in records
        if record.kind == SUBENTRY_PRICES
        and record.data[CONF_CONTRACT] == contract.record_id
        and date.fromisoformat(record.data[CONF_VALID_FROM]) <= day
    ]
    return max(later, key=lambda data: data[CONF_VALID_FROM], default=contract.data)


def counters_from(
    data: Mapping[str, Any], key: Callable[[Period], str] = counter_key
) -> dict[Period, Decimal]:
    """Return the counters filled in on a form."""
    return {
        period: to_decimal(data[key(period)])
        for period in Period
        if data.get(key(period)) is not None
    }


def _contract(record: Record, records: Iterable[Record]) -> Contract:
    """Return a contract with its own prices and the ones added later."""
    data = record.data
    start = date.fromisoformat(data[CONF_START])
    return Contract(
        supplier=data[CONF_SUPPLIER],
        start=start,
        closing_day=int(data[CONF_CLOSING_DAY]),
        terms=[
            _terms(data, start),
            *(
                _terms(other.data, date.fromisoformat(other.data[CONF_VALID_FROM]))
                for other in records
                if other.kind == SUBENTRY_PRICES
                and other.data[CONF_CONTRACT] == record.record_id
            ),
        ],
        cav_rule=FeeRule(data[CONF_CAV_RULE]),
        dgeg_rule=FeeRule(data[CONF_DGEG_RULE]),
        cav_on_own_invoice=data[CONF_CAV_ON_OWN_INVOICE],
        whole_kwh_limit=data[CONF_WHOLE_KWH_LIMIT],
    )


def _terms(data: Mapping[str, Any], valid_from: date) -> DatedTerms:
    """Return the prices saved by either the contract or the prices screen."""
    network = data.get(CONF_NETWORK_POWER_PER_DAY)
    until = data.get(CONF_DISCOUNT_UNTIL)
    return DatedTerms(
        valid_from=valid_from,
        discount_until=date.fromisoformat(until) if until else None,
        terms=Terms(
            contracted_kva=to_decimal(data[CONF_CONTRACTED_KVA]),
            energy_per_kwh=_energy_prices(data),
            index=_index(data),
            power_per_day=to_decimal(data[CONF_POWER_PER_DAY]),
            energy_discount=to_decimal(data.get(CONF_ENERGY_DISCOUNT, 0)) / 100,
            power_discount=to_decimal(data.get(CONF_POWER_DISCOUNT, 0)) / 100,
            network_power_per_day=None if network is None else to_decimal(network),
        ),
    )


def _energy_prices(data: Mapping[str, Any]) -> dict[Period, Decimal]:
    """Return the prices, or what an index adds to the market's part."""
    periods = PERIODS[data[CONF_TARIFF]]
    if not is_indexed(data):
        return {period: to_decimal(data[price_key(period)]) for period in periods}
    other = to_decimal(data.get(CONF_INDEX_OTHER_COSTS, 0))
    return {
        period: to_decimal(data[network_price_key(period)]) + other
        for period in periods
    }


def _index(data: Mapping[str, Any]) -> Index | None:
    """Return how prices follow the market, if they do."""
    if not is_indexed(data):
        return None
    losses = data.get(CONF_INDEX_LOSSES)
    margin = data.get(CONF_INDEX_MARGIN)
    return Index(
        kind=IndexKind(data[CONF_PRICING]),
        margin=ZERO if margin is None else to_decimal(margin),
        losses=None if losses is None else to_decimal(losses) / 100,
    )


def _invoice(data: Mapping[str, Any]) -> Invoice:
    """Return an invoice, with only what was filled in."""

    def optional(key: str) -> Decimal | None:
        value = data.get(key)
        return None if value is None else to_decimal(value)

    return Invoice(
        start=date.fromisoformat(data[CONF_START]),
        end=date.fromisoformat(data[CONF_END]),
        counters=counters_from(data) or None,
        cav_months=optional(CONF_CAV_MONTHS),
        dgeg_months=optional(CONF_DGEG_MONTHS),
        total=optional(CONF_TOTAL),
    )
