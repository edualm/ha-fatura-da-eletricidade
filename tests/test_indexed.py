"""Check indexed tariffs in Home Assistant, with OMIE's prices and statistics."""

import asyncio
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.db_schema import StatisticsShortTerm
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.recorder import get_instance
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, MockModule, mock_integration
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.fatura_da_eletricidade.billing import Period
from custom_components.fatura_da_eletricidade.const import DOMAIN
from custom_components.fatura_da_eletricidade.market_data import MarketData

from .test_integration import (
    CONTRACT,
    DAILY,
    SENSORS,
    TODAY,
    TRANSLATIONS,
    add_history,
    counters_on,
    go_to,
    lisbon,  # noqa: F401
    open_subentry,
    sensor,
    set_meter,
    set_up,
)

ONE_DAY = timedelta(days=1)
CET = ZoneInfo("CET")
INDEXED = {
    "network_price_simples": 0.05,
    "index_margin": 0.01,
    "index_losses": 10,
    "index_other_costs": 0.02,
    "power_per_day": 0.3,
}


class Omie:
    """Stands in for the OMIE integration."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Publish prices up to today: 10 cents, or 30 from 18:00 to 23:00.

        The last hour in Portugal is the first one of OMIE's next day.
        """
        self.asked: list[date] = []
        self.last = TODAY
        self.down = False
        mock_integration(hass, MockModule("omie"))
        self.entry = MockConfigEntry(domain="omie", state=ConfigEntryState.LOADED)
        self.entry.add_to_hass(hass)
        hass.services.async_register(
            "omie",
            "get_prices_for_date",
            self.prices,
            supports_response=SupportsResponse.ONLY,
        )

    async def prices(self, call: ServiceCall) -> ServiceResponse:
        """Answer like the real action does."""
        day = date.fromisoformat(call.data["date"])
        assert call.data["countries"] == ["pt"]
        self.asked.append(day)
        # The real one waits for the network, so other things run meanwhile.
        await asyncio.sleep(0)
        if self.down:
            raise HomeAssistantError("Can't connect")
        if day > self.last:
            raise ServiceValidationError("Not published yet")
        start = datetime.combine(day, time(), CET).astimezone(dt_util.UTC)
        end = datetime.combine(day + ONE_DAY, time(), CET).astimezone(dt_util.UTC)
        slots = []
        while start < end:
            local = start.astimezone(CET)
            slots.append(
                {
                    "start": local.isoformat(),
                    "end": (start + timedelta(minutes=15)).astimezone(CET).isoformat(),
                    # 18:00 in Portugal is 19:00 in Central Europe.
                    "price": 0.3 if local.hour >= 19 else 0.1,
                }
            )
            start += timedelta(minutes=15)
        return {"pt": slots}


@pytest.fixture
def omie(recorder_mock: Recorder, hass: HomeAssistant) -> Omie:
    """Have the OMIE integration working."""
    return Omie(hass)


async def add_prices(
    hass: HomeAssistant,
    entry: ConfigEntry,
    kind: str = "indexed_quarter_hour",
    valid_from: str = "2026-12-01",
    prices: dict[str, Any] = INDEXED,
) -> None:
    """Change to an indexed tariff with the same supplier."""
    screens = await open_subentry(hass, entry, "prices")
    result = await screens.fill(
        "dates",
        {
            "valid_from": valid_from,
            "contracted_kva": "5.75",
            "tariff": "simples",
            "pricing": kind,
        },
    )
    assert not result["errors"]
    result = await screens.fill("prices", prices)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)


async def add_five_minutes(hass: HomeAssistant, day: date, hours: range) -> None:
    """Add the recorder's detailed statistics, with usage only at some hours."""
    start = dt_util.start_of_local_day(day)
    for period, entity_id in SENSORS.items():
        kwh = float(counters_on(day - ONE_DAY)[period])
        step = float(DAILY[period]) / (len(hours) * 12)
        rows = []
        for number in range(24 * 12):
            if number // 12 in hours:
                kwh += step
            rows.append(
                StatisticData(
                    start=start + timedelta(minutes=5 * number), state=kwh, sum=0
                )
            )
        get_instance(hass).async_import_statistics(
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=None,
                source="recorder",
                statistic_id=entity_id,
                unit_class="energy",
                unit_of_measurement="kWh",
            ),
            rows,
            StatisticsShortTerm,
        )
    await async_wait_recording_done(hass)


async def test_omie_is_needed(hass: HomeAssistant) -> None:
    """The screens say what to do before an indexed tariff can be used."""
    entry = await set_up(hass)
    screens = await open_subentry(hass, entry, "prices")
    base = {"valid_from": "2026-12-01", "contracted_kva": "5.75"}
    result = await screens.fill(
        "dates", base | {"tariff": "simples", "pricing": "indexed_quarter_hour"}
    )
    assert result["errors"] == {"pricing": "omie_missing"}
    result = await screens.fill(
        "dates", base | {"tariff": "bi_horario", "pricing": "indexed_average"}
    )
    assert result["errors"] == {"pricing": "average_needs_single_rate"}


async def test_quarter_hour_tariff(
    hass: HomeAssistant, omie: Omie, hass_storage: dict[str, Any]
) -> None:
    """Usage from the detailed statistics is matched with OMIE's prices."""
    await add_history(hass, date(2026, 11, 28), TODAY - ONE_DAY * 3)
    # Two days when everything was used after 18:00.
    for days in (1, 2):
        await add_five_minutes(hass, TODAY - ONE_DAY * days, range(18, 24))
    entry = await set_up(hass)
    fixed = float(sensor(hass, "current_bill").state)
    await add_prices(hass, entry)

    market = entry.runtime_data._market.market
    evening = market.usage[TODAY - ONE_DAY][Period.VAZIO]
    assert evening[:72] == [0] * 72
    assert evening[72:] == pytest.approx([4.2 / 24] * 24, abs=1e-3)
    morning = market.usage[TODAY - ONE_DAY * 3][Period.VAZIO]
    assert morning == pytest.approx([4.2 / 96] * 96, abs=1e-3)
    first = market.usage[date(2026, 12, 1)][Period.VAZIO]
    assert first == pytest.approx([4.2 / 96] * 96, abs=1e-3)
    # The recorder deletes the details after some days, so they are saved.
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}.market"]["data"]["usage"]
    assert saved[(TODAY - ONE_DAY).isoformat()]["vazio"] == evening
    assert TODAY.isoformat() not in saved

    state = sensor(hass, "current_bill")
    assert float(state.state) != fixed
    # 30 November at the old price. Then 11.7 kWh a day: 17 normal days plus today
    # until 12:00, with 5 of 24 hours at 0.3, and 2 days with usage from 18:00.
    extra = 0.07

    def price(omie_price: float) -> float:
        return (omie_price + 0.01) * 1.1 + extra

    normal = (19 * price(0.1) + 5 * price(0.3)) / 24
    evening_only = (price(0.1) + 5 * price(0.3)) / 6
    energy = 11.7 * (17 * normal + 2 * evening_only + price(0.1))
    energy += 11.7 * 0.1671 * 0.8
    assert state.attributes["energy"] == pytest.approx(energy, abs=0.05)
    assert float(sensor(hass, "projected_bill").state) > float(state.state)

    # The price now, past the usage with 6% VAT.
    now = float(sensor(hass, "energy_price_ponta").state)
    assert now == pytest.approx((price(0.1) + 0.001) * 1.23, abs=1e-4)
    assert min(omie.asked) == date(2026, 12, 1)


async def test_price_changes_every_quarter_hour(
    hass: HomeAssistant, omie: Omie, freezer: FrozenDateTimeFactory
) -> None:
    """The Energy dashboard gets the new price as soon as it starts."""
    entry = await set_up(hass)
    await add_prices(hass, entry)
    await go_to(hass, freezer, TODAY, time(17, 50))
    before = float(sensor(hass, "energy_price_ponta").state)
    await go_to(hass, freezer, TODAY, time(18, 0))
    after = float(sensor(hass, "energy_price_ponta").state)
    assert after - before == pytest.approx(0.2 * 1.1 * 1.23, abs=1e-4)


async def test_average_tariff(hass: HomeAssistant, omie: Omie) -> None:
    """The average doesn't depend on when energy was used."""
    await add_history(hass, date(2026, 11, 28), TODAY - ONE_DAY)
    entry = await set_up(hass)
    await add_prices(hass, entry, "indexed_average", "2026-11-30")
    # 20 full days, and today until 12:15 without the evening.
    mean = (20 * (76 * 0.1 + 20 * 0.3) + 49 * 0.1) / (20 * 96 + 49)
    energy = 11.7 * 21 * ((mean + 0.01) * 1.1 + 0.07)
    state = sensor(hass, "current_bill")
    assert state.attributes["energy"] == pytest.approx(energy, abs=0.02)
    assert state.attributes["estimated"] is False


async def test_prices_are_saved(
    hass: HomeAssistant,
    omie: Omie,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Each day is asked for once, even after a restart."""
    entry = await set_up(hass)
    await add_prices(hass, entry)
    asked = [day for day in omie.asked if day <= TODAY]
    assert len(asked) == len(set(asked)) == 20
    before = sensor(hass, "current_bill").state

    omie.asked.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(omie.asked) <= {TODAY + ONE_DAY}
    assert sensor(hass, "current_bill").state == before

    # Tomorrow's prices are published during the afternoon.
    omie.last = TODAY + ONE_DAY
    await go_to(hass, freezer, TODAY, time(14, 0, 30))
    omie.asked.clear()
    await go_to(hass, freezer, TODAY, time(14, 15, 30))
    assert omie.asked == []

    # The next ones aren't out in the morning, so there is no point in asking.
    await go_to(hass, freezer, TODAY + ONE_DAY, time(8, 0, 30))
    assert omie.asked == []

    key = f"{DOMAIN}.{entry.entry_id}.market"
    assert (TODAY + ONE_DAY).isoformat() in hass_storage[key]["data"]["prices"]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_omie_is_down(
    hass: HomeAssistant, omie: Omie, freezer: FrozenDateTimeFactory
) -> None:
    """It gives up after one failure and gets everything later."""
    omie.down = True
    entry = await set_up(hass)
    await add_prices(hass, entry)
    assert omie.asked == [date(2026, 12, 1)]
    assert sensor(hass, "current_bill").state == "unknown"
    omie.down = False
    await go_to(hass, freezer, TODAY, time(12, 15, 30))
    assert float(sensor(hass, "current_bill").state) > 0


async def test_updates_do_not_overlap(hass: HomeAssistant, omie: Omie) -> None:
    """A slow first download isn't started again."""
    await set_up(hass)
    data = MarketData(hass, "test", SENSORS)
    first = date(2026, 12, 1)
    await asyncio.gather(data.async_update(first), data.async_update(first))
    assert len(omie.asked) == len(set(omie.asked)) == 21


async def test_repairs(
    hass: HomeAssistant,
    omie: Omie,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Repairs explains missing prices, and clears itself."""

    def issues() -> set[str]:
        return {i.translation_key for i in issue_registry.issues.values()}

    entry = await set_up(hass)
    await add_prices(hass, entry)
    assert issues() == set()

    # OMIE stops publishing.
    tomorrow = TODAY + ONE_DAY
    set_meter(hass, counters_on(tomorrow))
    await go_to(hass, freezer, tomorrow, time(14, 0, 30))
    assert issues() == set()
    await go_to(hass, freezer, tomorrow + ONE_DAY, time(14, 0, 30))
    assert issues() == {"prices_missing"}
    assert issues() <= TRANSLATIONS["issues"].keys()
    assert sensor(hass, "energy_price_ponta").state == "unknown"
    # Most of the bill is still known.
    assert sensor(hass, "current_bill").attributes["estimated"] is True

    omie.last = tomorrow + ONE_DAY
    await go_to(hass, freezer, tomorrow + ONE_DAY, time(14, 15, 30))
    assert issues() == set()
    assert float(sensor(hass, "energy_price_ponta").state) > 0

    omie.entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await go_to(hass, freezer, tomorrow + ONE_DAY * 3, time(14, 30, 30))
    assert issues() == {"omie_missing"}
    assert issues() <= TRANSLATIONS["issues"].keys()

    # Going back to fixed prices, none of this matters.
    [prices] = entry.get_subentries_of_type("prices")
    hass.config_entries.async_remove_subentry(entry, prices.subentry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issues() == set()


async def test_missing_loss_profile(
    hass: HomeAssistant, omie: Omie, issue_registry: ir.IssueRegistry, monkeypatch: Any
) -> None:
    """An old version says it has no losses for a new year."""
    monkeypatch.setattr(
        "custom_components.fatura_da_eletricidade.market_data.load_losses",
        lambda year: None,
    )
    entry = await set_up(hass)
    profile = {k: v for k, v in INDEXED.items() if k != "index_losses"}
    await add_prices(hass, entry, prices=profile)
    [issue] = issue_registry.issues.values()
    assert issue.translation_key == "losses_missing"
    assert issue.translation_key in TRANSLATIONS["issues"]
    assert sensor(hass, "current_bill").state == "unavailable"


async def test_switch_to_an_indexed_contract(hass: HomeAssistant, omie: Omie) -> None:
    """A new contract can be indexed from the start, and be edited."""
    entry = await set_up(hass)
    screens = await open_subentry(hass, entry, "contract")
    new = {"supplier": "Coopérnico", "start": "2026-12-11"}
    new |= {"pricing": "indexed_quarter_hour"}
    await screens.fill("contract", CONTRACT | new)
    await screens.fill("prices", INDEXED)
    result = await screens.fill("fees", screens.suggested())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    state = sensor(hass, "current_bill")
    assert state.attributes["supplier"] == "Coopérnico"
    assert float(state.state) > 0
    assert float(sensor(hass, "last_bill").state) > 0

    contract = entry.get_subentries_of_type("contract")[1]
    screens = await open_subentry(hass, entry, "contract", contract.subentry_id)
    assert screens.suggested()["pricing"] == "indexed_quarter_hour"
    await screens.fill("contract", CONTRACT | new)
    assert screens.suggested() == INDEXED
    await screens.fill("prices", INDEXED)
