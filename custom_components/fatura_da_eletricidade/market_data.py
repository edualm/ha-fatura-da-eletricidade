"""Collect what indexed tariffs need: OMIE prices and quarter-hourly usage."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import TypedDict

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .account import ONE_DAY
from .billing import Period
from .const import DOMAIN
from .market import Market, load_losses, quarter_of
from .readings import async_read_quarters

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
OMIE_DOMAIN = "omie"
OMIE_ACTION = "get_prices_for_date"
# OMIE publishes prices for each quarter hour since this day.
FIRST_PRICES = date(2025, 10, 1)
# Enough for the current bill, the last one and the month.
DAYS_NEEDED = 75
DAYS_KEPT = 400


class StoredPrices(TypedDict):
    """OMIE's prices for a day, in EUR/kWh, from a quarter hour onwards."""

    first: int
    prices: list[float]


class StoredMarket(TypedDict):
    """Market data as it is saved."""

    prices: dict[str, StoredPrices]
    usage: dict[str, dict[str, list[float]]]


def omie_ready(hass: HomeAssistant) -> bool:
    """Return whether the OMIE integration can give prices."""
    return any(
        entry.state is ConfigEntryState.LOADED
        for entry in hass.config_entries.async_entries(OMIE_DOMAIN)
    )


class MarketData:
    """Keep the market's data, asking only for what is missing."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, sensors: Mapping[str, str]
    ) -> None:
        """Set up the storage."""
        self._hass = hass
        self._sensors = sensors
        self._updating = asyncio.Lock()
        self._store = Store[StoredMarket](
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.market"
        )
        # OMIE's days follow Central European Time.
        self._prices: dict[date, StoredPrices] = {}
        self.market = Market(
            timezone=dt_util.get_default_time_zone(), now=quarter_of(dt_util.now())
        )

    async def async_load(self) -> None:
        """Load what was saved, and the loss profiles."""
        today = dt_util.now().date()
        years = (today.year - 1, today.year, today.year + 1)
        self.market.losses = await self._hass.async_add_executor_job(_losses, years)
        if (stored := await self._store.async_load()) is None:
            return
        for day, prices in stored["prices"].items():
            self._add_prices(date.fromisoformat(day), prices)
        self.market.usage = {
            date.fromisoformat(day): {Period(p): kwh for p, kwh in usage.items()}
            for day, usage in stored["usage"].items()
        }

    async def async_remove(self) -> None:
        """Delete what was saved."""
        await self._store.async_remove()

    @callback
    def tick(self) -> None:
        """Move on to the current quarter hour."""
        self.market.now = quarter_of(dt_util.now())

    def missing_prices(self, first: date) -> date | None:
        """Return the first finished day without prices."""
        yesterday = dt_util.now().date() - ONE_DAY
        return next(iter(self._missing(first, yesterday)), None)

    async def async_update(self, first: date) -> None:
        """Get the prices and usage that are missing since a day."""
        if self._updating.locked():
            return
        async with self._updating:
            await self._async_update(first)

    async def _async_update(self, first: date) -> None:
        """Get what is missing, one request at a time."""
        self.tick()
        now = dt_util.now()
        today = now.date()
        first = max(first, today - timedelta(days=DAYS_NEEDED))
        changed = await self._async_update_usage(first, today)
        # The last hour of a day in Portugal is on OMIE's next day.
        changed |= await self._async_update_prices(first, today + ONE_DAY)
        if changed:
            await self._async_save(today)

    async def _async_update_prices(self, first: date, last: date) -> bool:
        """Ask the OMIE integration for the days without prices."""
        if not omie_ready(self._hass):
            return False
        changed = False
        for day in self._missing(first, last):
            if day == last and dt_util.utcnow().hour < 11:
                # Tomorrow's prices come out around 13:00 in Spain.
                break
            try:
                response = await self._hass.services.async_call(
                    OMIE_DOMAIN,
                    OMIE_ACTION,
                    {"date": day.isoformat(), "countries": ["pt"]},
                    blocking=True,
                    return_response=True,
                )
            except ServiceValidationError as err:
                _LOGGER.debug("OMIE has no prices for %s: %s", day, err)
                continue
            except HomeAssistantError as err:
                _LOGGER.debug("Could not get OMIE prices: %s", err)
                break
            slots = response["pt"] if response else []
            if not isinstance(slots, list) or not slots:
                continue
            start = datetime.fromisoformat(slots[0]["start"])
            self._add_prices(
                day,
                StoredPrices(
                    first=quarter_of(start),
                    prices=[round(slot["price"], 6) for slot in slots],
                ),
            )
            changed = True
        return changed

    async def _async_update_usage(self, first: date, today: date) -> bool:
        """Read when energy was used from the recorder's statistics."""
        usage = self.market.usage
        missing = [day for day in _days(first, today - ONE_DAY) if day not in usage]
        found = await async_read_quarters(
            self._hass, self._sensors, missing[0] if missing else today, today
        )
        complete = {day: found[day] for day in missing if day in found}
        self.market.usage = usage | complete
        if today in found:
            self.market.usage[today] = found[today]
        return bool(complete)

    def _missing(self, first: date, last: date) -> list[date]:
        """Return the days without prices."""
        days = _days(max(first, FIRST_PRICES), last)
        return [day for day in days if day not in self._prices]

    def _add_prices(self, day: date, stored: StoredPrices) -> None:
        """Make a day's prices available."""
        self._prices[day] = stored
        self.market.prices.update(enumerate(stored["prices"], stored["first"]))

    async def _async_save(self, today: date) -> None:
        """Save what is still useful, except for today's usage."""
        oldest = today - timedelta(days=DAYS_KEPT)
        await self._store.async_save(
            StoredMarket(
                prices={
                    day.isoformat(): prices
                    for day, prices in sorted(self._prices.items())
                    if day >= oldest
                },
                usage={
                    day.isoformat(): {p.value: list(kwh) for p, kwh in usage.items()}
                    for day, usage in sorted(self.market.usage.items())
                    if oldest <= day < today
                },
            )
        )


def _losses(years: tuple[int, ...]) -> dict[int, list[float]]:
    """Read the loss profiles that this version has."""
    profiles = {year: load_losses(year) for year in years}
    return {year: losses for year, losses in profiles.items() if losses is not None}


def _days(first: date, last: date) -> list[date]:
    """Return the days from one to another, both included."""
    return [first + ONE_DAY * n for n in range((last - first).days + 1)]
