"""Sensors for Fatura da Eletricidade."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .account import AccountBill, MonthCost
from .billing import LineKind, Period
from .const import CONF_SENSORS, DOMAIN
from .coordinator import FaturaConfigEntry, FaturaCoordinator, Figures

PARALLEL_UPDATES = 0
# Amounts of money need the currency code rather than its symbol.
EURO = "EUR"


@dataclass(frozen=True, kw_only=True)
class CostDescription(SensorEntityDescription):
    """Describe a sensor that shows what a bill or a month costs."""

    figure: Callable[[Figures], AccountBill | MonthCost | None]


COSTS = (
    CostDescription(
        key="current_bill",
        translation_key="current_bill",
        state_class=SensorStateClass.TOTAL,
        figure=lambda figures: figures.current,
    ),
    CostDescription(
        key="projected_bill",
        translation_key="projected_bill",
        figure=lambda figures: figures.projected,
    ),
    CostDescription(
        key="this_month",
        translation_key="this_month",
        state_class=SensorStateClass.TOTAL,
        figure=lambda figures: figures.month,
    ),
    CostDescription(
        key="last_bill",
        translation_key="last_bill",
        figure=lambda figures: figures.last,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FaturaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            *(CostSensor(coordinator, description) for description in COSTS),
            *(
                EnergyPriceSensor(coordinator, Period(period))
                for period in entry.data[CONF_SENSORS]
            ),
            PowerPriceSensor(coordinator),
        ]
    )


class FaturaSensor(CoordinatorEntity[FaturaCoordinator], SensorEntity):
    """A sensor that belongs to the home's electricity supply."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: FaturaCoordinator, key: str) -> None:
        """Set up the sensor."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            entry_type=DeviceEntryType.SERVICE,
        )


class CostSensor(FaturaSensor):
    """What a bill or a month costs, including VAT."""

    entity_description: CostDescription
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = EURO
    _attr_suggested_display_precision = 2
    _unrecorded_attributes = frozenset({"energy", "power", "taxes_and_fees", "vat"})

    def __init__(
        self, coordinator: FaturaCoordinator, description: CostDescription
    ) -> None:
        """Set up the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def _figure(self) -> AccountBill | MonthCost | None:
        """Return the bill or month to show."""
        return self.entity_description.figure(self.coordinator.data)

    @property
    def native_value(self) -> Decimal | None:
        """Return the amount."""
        figure = self._figure
        if isinstance(figure, AccountBill):
            return figure.bill.total
        return figure.total if figure else None

    @property
    def last_reset(self) -> datetime | None:
        """Return when the amount started from zero."""
        if self.state_class is None or (figure := self._figure) is None:
            return None
        return dt_util.start_of_local_day(figure.start)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return what the amount is made of."""
        figure = self._figure
        if figure is None:
            return None
        bills = [figure.bill] if isinstance(figure, AccountBill) else figure.bills

        def net(*kinds: LineKind) -> float:
            return float(sum(bill.net_of(*kinds) for bill in bills))

        attributes: dict[str, str | float | bool | date | None] = {
            "start": figure.start,
            "usage": float(sum(bill.kwh for bill in bills)),
            "energy": net(LineKind.ENERGY),
            "power": net(LineKind.POWER),
            "taxes_and_fees": net(LineKind.IEC, LineKind.DGEG, LineKind.CAV),
            "vat": float(sum(bill.vat for bill in bills)),
            "estimated": figure.estimated,
        }
        if isinstance(figure, AccountBill):
            attributes |= {"end": figure.end, "supplier": figure.contract.supplier}
        if self.entity_description.key == "last_bill" and isinstance(
            figure, AccountBill
        ):
            total = figure.invoice.total if figure.invoice else None
            difference = figure.difference
            attributes |= {
                "invoice_total": None if total is None else float(total),
                "difference": None if difference is None else float(difference),
            }
        return attributes


class PriceSensor(FaturaSensor):
    """A price that applies now, including VAT and discounts."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 4


class EnergyPriceSensor(PriceSensor):
    """What one more kWh costs now, for the Energy dashboard."""

    _attr_native_unit_of_measurement = f"{EURO}/{UnitOfEnergy.KILO_WATT_HOUR}"

    def __init__(self, coordinator: FaturaCoordinator, period: Period) -> None:
        """Set up the sensor."""
        super().__init__(coordinator, f"energy_price_{period}")
        self._attr_translation_key = f"energy_price_{period}"
        self._period = period

    @property
    def native_value(self) -> Decimal | None:
        """Return the price including VAT."""
        return self.coordinator.data.prices[self._period]


class PowerPriceSensor(PriceSensor):
    """What a day of contracted power costs."""

    _attr_native_unit_of_measurement = f"{EURO}/{UnitOfTime.DAYS}"
    _attr_translation_key = "power_price"

    def __init__(self, coordinator: FaturaCoordinator) -> None:
        """Set up the sensor."""
        super().__init__(coordinator, "power_price")

    @property
    def native_value(self) -> Decimal | None:
        """Return the price including VAT."""
        return self.coordinator.data.power_price
