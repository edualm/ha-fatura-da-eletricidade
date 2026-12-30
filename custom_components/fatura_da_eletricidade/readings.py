"""Read the meter's counters and keep one reading per day."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import TypedDict

from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .account import KWH_STEP, ONE_DAY, READING_TOLERANCE, Counters
from .billing import Period
from .const import DOMAIN
from .market import QUARTER_SECONDS, quarter_of

STORAGE_VERSION = 1
# More than the highest normal low voltage power can use in a day.
MAX_DAILY_KWH = Decimal(1000)


class StoredReadings(TypedDict):
    """Readings as they are saved."""

    # The first day already looked up in Home Assistant's history.
    checked_from: str | None
    readings: dict[str, dict[str, str]]


class Readings:
    """The counters at the end of each day."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Set up the storage."""
        self._store = Store[StoredReadings](
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}"
        )
        self.days: dict[date, Counters] = {}
        self.checked_from: date | None = None

    async def async_load(self) -> None:
        """Load the saved readings."""
        if (stored := await self._store.async_load()) is None:
            return
        self.days = {
            date.fromisoformat(day): {
                Period(period): Decimal(kwh) for period, kwh in counters.items()
            }
            for day, counters in stored["readings"].items()
        }
        if stored["checked_from"] is not None:
            self.checked_from = date.fromisoformat(stored["checked_from"])

    async def async_save(self) -> None:
        """Save the readings."""
        await self._store.async_save(
            StoredReadings(
                checked_from=self.checked_from and self.checked_from.isoformat(),
                readings={
                    day.isoformat(): {
                        period.value: str(kwh) for period, kwh in counters.items()
                    }
                    for day, counters in sorted(self.days.items())
                },
            )
        )

    async def async_remove(self) -> None:
        """Delete the saved readings."""
        await self._store.async_remove()


def read_counters(
    hass: HomeAssistant, sensors: Mapping[str, str]
) -> dict[Period, Decimal] | None:
    """Return what the meter shows now, or nothing if any counter is missing."""
    counters = {}
    for period, entity_id in sensors.items():
        state = hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        try:
            value = float(state.state)
        except ValueError:
            return None
        if unit not in EnergyConverter.VALID_UNITS or not math.isfinite(value):
            return None
        counters[Period(period)] = _kwh(
            EnergyConverter.convert(value, unit, UnitOfEnergy.KILO_WATT_HOUR)
        )
    return counters


async def async_read_history(
    hass: HomeAssistant, sensors: Mapping[str, str], first: date, last: date
) -> dict[date, Counters]:
    """Return the end-of-day counters from Home Assistant's long-term statistics.

    Days without statistics for their last hour are left out: an older value
    would look like a reading taken at midnight.
    """
    if first > last:
        return {}
    statistics = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.start_of_local_day(first),
        dt_util.start_of_local_day(last + ONE_DAY),
        set(sensors.values()),
        "hour",
        {EnergyConverter.UNIT_CLASS: UnitOfEnergy.KILO_WATT_HOUR},
        {"state"},
    )
    history: dict[date, dict[Period, Decimal]] = {}
    for period, entity_id in sensors.items():
        for row in statistics.get(entity_id, []):
            end = dt_util.as_local(dt_util.utc_from_timestamp(row["end"]))
            value = row.get("state")
            if (end.hour, end.minute) == (0, 0) and value is not None:
                day = end.date() - ONE_DAY
                history.setdefault(day, {})[Period(period)] = _kwh(value)
    return {
        day: counters
        for day, counters in sorted(history.items())
        if len(counters) == len(sensors)
    }


async def async_read_quarters(
    hass: HomeAssistant, sensors: Mapping[str, str], first: date, last: date
) -> dict[date, dict[Period, list[float]]]:
    """Return the kWh used in each quarter hour of some days.

    The recorder keeps every 5 minutes for some days, and every hour for good.
    Usage between two known values is taken as even.
    """
    start = dt_util.start_of_local_day(first)
    end = dt_util.start_of_local_day(last + ONE_DAY)
    known: dict[Period, dict[int, float]] = {Period(period): {} for period in sensors}
    for resolution in ("hour", "5minute"):
        statistics = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            start - timedelta(hours=1),
            end,
            set(sensors.values()),
            resolution,
            {EnergyConverter.UNIT_CLASS: UnitOfEnergy.KILO_WATT_HOUR},
            {"state"},
        )
        for period, entity_id in sensors.items():
            for row in statistics.get(entity_id, []):
                quarter, seconds = divmod(int(row["end"]), QUARTER_SECONDS)
                if not seconds and (value := row.get("state")) is not None:
                    known[Period(period)][quarter] = value
    used = {period: _spread(counters) for period, counters in known.items()}

    days: dict[date, dict[Period, list[float]]] = {}
    for number in range((last - first).days + 1):
        day = first + ONE_DAY * number
        quarters = range(
            quarter_of(dt_util.start_of_local_day(day)),
            quarter_of(dt_util.start_of_local_day(day + ONE_DAY)),
        )
        if all(any(q in kwh for q in quarters) for kwh in used.values()):
            days[day] = {
                period: [round(kwh.get(q, 0), 4) for q in quarters]
                for period, kwh in used.items()
            }
    return days


def _spread(counters: Mapping[int, float]) -> dict[int, float]:
    """Return the usage in each quarter hour between known counters."""
    used = {}
    for older, newer in pairwise(sorted(counters)):
        kwh = counters[newer] - counters[older]
        if not 0 <= kwh <= MAX_DAILY_KWH:
            # A momentary wrong value or a new meter.
            kwh = 0
        for quarter in range(older, newer):
            used[quarter] = kwh / (newer - older)
    return used


def follows(older_day: date, older: Counters, newer_day: date, newer: Counters) -> bool:
    """Return whether one reading can come after another on the same meter."""
    if older.keys() != newer.keys():
        return False
    most = MAX_DAILY_KWH * ((newer_day - older_day).days + 1)
    return all(
        -READING_TOLERANCE <= newer[period] - older[period] <= most for period in older
    )


def merge_history(
    readings: Mapping[date, Counters], history: Mapping[date, Counters]
) -> dict[date, Counters]:
    """Add the days from history that agree with the readings around them.

    It goes back from the newest reading, so counters from a previous meter and
    momentary wrong values are left out.
    """
    merged: dict[date, Counters] = {}
    newer: tuple[date, Counters] | None = None
    for day in sorted(readings.keys() | history.keys(), reverse=True):
        if day in readings:
            counters = readings[day]
        else:
            counters = history[day]
            older_day = max((d for d in readings if d < day), default=None)
            if newer is not None and not follows(day, counters, *newer):
                continue
            if older_day is not None and not follows(
                older_day, readings[older_day], day, counters
            ):
                continue
        merged[day] = counters
        newer = (day, counters)
    return dict(sorted(merged.items()))


def _kwh(value: float) -> Decimal:
    """Convert a counter to kWh with the precision meters have."""
    return Decimal(str(value)).quantize(KWH_STEP)
