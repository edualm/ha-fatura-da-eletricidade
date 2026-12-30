"""Keep the figures up to date with the meter."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_registry import EventEntityRegistryUpdatedData
from homeassistant.helpers.event import (
    async_call_later,
    async_track_entity_registry_updated_event,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .account import (
    ONE_DAY,
    Account,
    AccountBill,
    AccountError,
    Counters,
    MonthCost,
    follows,
)
from .billing import TAX_RULES, Period
from .const import (
    CONF_HISTORY_FROM,
    CONF_SENSORS,
    CONF_START,
    DOMAIN,
    SUBENTRY_CONTRACT,
)
from .market_data import MarketData, omie_ready
from .readings import (
    Readings,
    async_read_history,
    merge_history,
    read_counters,
)
from .records import Record, build_account, indexed_since, meter_changes

_LOGGER = logging.getLogger(__name__)

# Meters update several counters one after the other.
UPDATE_DELAY = 5
# Statistics for the last days may be completed later, after a restart.
RETRY_DAYS = 7
ISSUE_NO_CONTRACT = "no_contract"
ISSUE_METER_WENT_BACK = "meter_went_back"
ISSUE_OMIE_MISSING = "omie_missing"
ISSUE_PRICES_MISSING = "prices_missing"

type FaturaConfigEntry = ConfigEntry[FaturaCoordinator]


@dataclass(frozen=True, kw_only=True)
class Figures:
    """Everything the sensors show."""

    current: AccountBill | None
    projected: AccountBill | None
    last: AccountBill | None
    month: MonthCost | None
    prices: Mapping[Period, Decimal | None]
    power_price: Decimal | None


def entry_records(entry: ConfigEntry) -> list[Record]:
    """Return an entry's contracts, prices, invoices and new meters."""
    return [
        Record(
            record_id=subentry.subentry_id,
            kind=subentry.subentry_type,
            data=subentry.data,
        )
        for subentry in entry.subentries.values()
    ]


class FaturaCoordinator(DataUpdateCoordinator[Figures]):
    """Work out the figures again whenever the meter or the date changes."""

    config_entry: FaturaConfigEntry

    def __init__(self, hass: HomeAssistant, entry: FaturaConfigEntry) -> None:
        """Set up the coordinator."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=entry.title)
        self._sensors: Mapping[str, str] = entry.data[CONF_SENSORS]
        self._records = entry_records(entry)
        self._meter_changes = meter_changes(self._records)
        self._readings = Readings(hass, entry.entry_id)
        self._indexed_since = indexed_since(self._records)
        self._market = (
            MarketData(hass, entry.entry_id, self._sensors)
            if self._indexed_since is not None
            else None
        )
        self._latest: tuple[date, Counters] | None = None
        self._went_back = False
        self._pending: CALLBACK_TYPE | None = None

    async def async_start(self) -> None:
        """Load the readings and start following the meter."""
        await self._readings.async_load()
        self._read_meter()
        if not self._went_back:
            self._report(ISSUE_METER_WENT_BACK, active=False)
        await self._async_fill_from_history()
        if self._market is not None:
            await self._market.async_load()
        self._calculate()

        entry = self.config_entry
        if self._market is not None:
            # The first time it asks for many days, which shouldn't delay startup.
            entry.async_create_background_task(
                self.hass, self._async_update_market(), f"{DOMAIN} market"
            )
            for action, second in (
                (self._quarter_started, 0),
                (self._async_quarter_recorded, 30),
            ):
                entry.async_on_unload(
                    async_track_time_change(
                        self.hass, action, minute=[0, 15, 30, 45], second=second
                    )
                )
        else:
            for issue in (ISSUE_OMIE_MISSING, ISSUE_PRICES_MISSING):
                self._report(issue, active=False)
        sensors = list(self._sensors.values())
        for unsubscribe in (
            async_track_state_change_event(self.hass, sensors, self._meter_changed),
            async_track_entity_registry_updated_event(
                self.hass, sensors, self._sensor_renamed
            ),
            async_track_time_change(self.hass, self._async_day_ended, 0, 0, 0),
            async_track_time_change(self.hass, self._async_after_midnight, 0, 15, 0),
            self._cancel_pending,
        ):
            entry.async_on_unload(unsubscribe)

    @property
    def readings(self) -> dict[date, Counters]:
        """Return every reading, with what the meter shows now as today's."""
        readings = dict(self._readings.days)
        if self._latest is not None and self._latest[0] == dt_util.now().date():
            readings[self._latest[0]] = self._latest[1]
        return readings

    @callback
    def _read_meter(self) -> Counters | None:
        """Read the meter and return its counters if they make sense.

        Sensors can become unavailable or briefly show zero, for example while a
        device restarts. The figures then stay as they were.
        """
        counters = read_counters(self.hass, self._sensors)
        if counters is None:
            return None
        today = dt_util.now().date()
        if self._readings.days:
            last = max(self._readings.days)
            if not follows(
                last, self._readings.days[last], today, counters, self._meter_changes
            ):
                self._went_back = True
                return None
        self._went_back = False
        self._latest = (today, counters)
        return counters

    @callback
    def _meter_changed(self, _event: Event) -> None:
        """Wait for the other counters before working out the figures."""
        if self._pending is None:
            self._pending = async_call_later(self.hass, UPDATE_DELAY, self._update)

    @callback
    def _update(self, _now: datetime) -> None:
        """Work out the figures with the meter's new counters."""
        self._pending = None
        self._read_meter()
        self._calculate()

    @callback
    def _cancel_pending(self) -> None:
        """Forget an update that is waiting."""
        if self._pending is not None:
            self._pending()
            self._pending = None

    @callback
    def _sensor_renamed(self, event: Event[EventEntityRegistryUpdatedData]) -> None:
        """Follow a sensor whose entity ID changes."""
        if event.data["action"] != "update" or "old_entity_id" not in event.data:
            return
        old, new = event.data["old_entity_id"], event.data["entity_id"]
        sensors = {
            period: new if entity_id == old else entity_id
            for period, entity_id in self._sensors.items()
        }
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_SENSORS: sensors},
        )

    @callback
    def _quarter_started(self, _now: datetime) -> None:
        """Show the new quarter hour's price straight away."""
        self._calculate()

    async def _async_quarter_recorded(self, _now: datetime) -> None:
        """Use the statistics of the quarter hour that ended."""
        await self._async_update_market()

    async def _async_update_market(self) -> None:
        """Get the market's data that is missing."""
        if self._market is None or self._indexed_since is None:
            return
        # A contract that is yet to start only needs prices from that day.
        await self._market.async_update(self._indexed_since)
        ready = omie_ready(self.hass)
        missing = self._market.missing_prices(
            max(self._indexed_since, dt_util.now().date() - ONE_DAY * RETRY_DAYS)
        )
        self._report(ISSUE_OMIE_MISSING, active=not ready)
        self._report(
            ISSUE_PRICES_MISSING, active=ready and missing is not None, day=missing
        )
        self._calculate()

    async def _async_day_ended(self, now: datetime) -> None:
        """Keep the reading of the day that just ended."""
        if (counters := self._read_meter()) is not None:
            self._readings.days[now.date() - ONE_DAY] = counters
            await self._readings.async_save()
        self._report(ISSUE_METER_WENT_BACK, active=self._went_back)
        self._calculate()

    async def _async_after_midnight(self, _now: datetime) -> None:
        """Look for the reading in history if the meter was unavailable."""
        await self._async_fill_from_history()
        self._calculate()

    async def _async_fill_from_history(self) -> None:
        """Look up the days that have no reading yet, back to the first contract."""
        starts = [
            date.fromisoformat(record.data[CONF_START])
            for record in self._records
            if record.kind == SUBENTRY_CONTRACT
        ]
        if not starts:
            return
        first = max(min(starts), TAX_RULES[0].valid_from) - ONE_DAY
        if history_from := self.config_entry.data.get(CONF_HISTORY_FROM):
            first = max(first, date.fromisoformat(history_from))
        today = dt_util.now().date()

        store = self._readings
        # Readings that didn't fit may do so once a new meter is known.
        meters = [change.day.isoformat() for change in self._meter_changes]
        if (
            store.checked_from is None
            or store.checked_from > first
            or store.checked_with != meters
        ):
            search_from = first
        else:
            recent = (today - ONE_DAY * days for days in range(RETRY_DAYS, 0, -1))
            search_from = next(
                (day for day in recent if day >= first and day not in store.days),
                today,
            )
        if search_from == today:
            return
        history = await async_read_history(
            self.hass, self._sensors, search_from, today - ONE_DAY
        )
        merged = merge_history(self.readings, history, self._meter_changes)
        merged.pop(today, None)
        store.days = merged
        store.checked_from = min(first, store.checked_from or first)
        store.checked_with = meters
        await store.async_save()

    @callback
    def _calculate(self) -> None:
        """Work out the figures and tell the sensors."""
        problem: AccountError | None = None
        market = None
        if self._market is not None:
            self._market.tick()
            market = self._market.market
        try:
            figures = self._figures(
                build_account(
                    self.config_entry.data, self._records, self.readings, market
                )
            )
        except AccountError as err:
            problem = err
            self.async_set_update_error(UpdateFailed(str(err)))
        else:
            self.async_set_updated_data(figures)
        self._report_problem(problem)

    def _figures(self, account: Account) -> Figures:
        """Return today's figures."""
        today = dt_util.now().date()
        return Figures(
            current=account.bill_on(today),
            projected=account.projected_bill(today),
            last=account.last_bill(today),
            month=account.month(today),
            prices={
                Period(period): account.energy_price(Period(period), today)
                for period in self._sensors
            },
            power_price=account.power_price(today),
        )

    @callback
    def _report_problem(self, problem: AccountError | None) -> None:
        """Explain in Repairs why there are no figures."""
        has_contract = any(r.kind == SUBENTRY_CONTRACT for r in self._records)
        self._report(ISSUE_NO_CONTRACT, active=not has_contract)
        self._report(
            "calculation",
            active=problem is not None,
            translation_key=problem.problem.value if problem else None,
            day=problem.day if problem else None,
        )

    @callback
    def _report(
        self,
        issue: str,
        *,
        active: bool,
        translation_key: str | None = None,
        day: date | None = None,
    ) -> None:
        """Create or clear an issue."""
        issue_id = f"{issue}_{self.config_entry.entry_id}"
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=translation_key or issue,
            translation_placeholders={
                "name": self.config_entry.title,
                "day": day.isoformat() if day else "",
            },
        )
