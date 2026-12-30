"""Check the integration in Home Assistant, from the setup screens to the sensors."""

import json
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.config_entries import SOURCE_USER, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, section
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.fatura_da_eletricidade.account import (
    Account,
    Contract,
    DatedTerms,
    FeeRule,
)
from custom_components.fatura_da_eletricidade.billing import Period
from custom_components.fatura_da_eletricidade.const import DOMAIN

from .test_invoices import EDP_2026

ONE_DAY = timedelta(days=1)
TRANSLATIONS = json.loads(
    (
        Path(__file__).parent.parent
        / "custom_components/fatura_da_eletricidade/translations/en.json"
    ).read_text()
)
SENSORS = {
    "vazio": "sensor.meter_vazio",
    "ponta": "sensor.meter_ponta",
    "cheias": "sensor.meter_cheias",
}
# Usage per day of each counter.
DAILY = {"vazio": D("4.2"), "ponta": D("2.1"), "cheias": D("5.4")}
CLOSED = date(2026, 11, 29)
TODAY = date(2026, 12, 20)
METER = {
    "meter": "tri_horario",
    **{f"counter_{period}": entity_id for period, entity_id in SENSORS.items()},
    "large_family": False,
}
CONTRACT = {
    "supplier": "EDP Comercial",
    "start": "2025-07-06",
    "contracted_kva": "5.75",
    "tariff": "simples",
    "pricing": "fixed",
    "closing_day": 29,
}
PRICES = {
    "price_simples": 0.1671,
    "power_per_day": 0.5203,
    "energy_discount": 20,
    "power_discount": 20,
    "discount_until": "2027-09-30",
}
EDP_FEES = {
    "cav_rule": "skip_partial_first_bill",
    "dgeg_rule": "skip_partial_first_bill",
    "cav_on_own_invoice": True,
    "whole_kwh_limit": True,
}


def counters_on(day: date) -> dict[str, D]:
    """Return the counters at the end of a day, with the same usage every day."""
    days = (day - CLOSED).days
    return {period: 4000 + kwh * days for period, kwh in DAILY.items()}


def invoice_input(day: date = CLOSED) -> dict[str, Any]:
    """Return the first invoice as typed on the form."""
    return {
        "start": "2026-10-30",
        "end": day.isoformat(),
        **{f"counter_{p}": float(kwh) for p, kwh in counters_on(day).items()},
    }


def set_meter(hass: HomeAssistant, counters: Mapping[str, Any]) -> None:
    """Show counters on the meter's sensors."""
    for period, kwh in counters.items():
        hass.states.async_set(
            SENSORS[period],
            str(kwh),
            {"unit_of_measurement": "kWh", "device_class": "energy"},
        )


async def add_history(
    hass: HomeAssistant,
    first: date,
    last: date,
    replaced: Mapping[str, D] | None = None,
) -> None:
    """Add hourly statistics like the ones a meter leaves behind."""
    for period, entity_id in SENSORS.items():
        rows = []
        start = dt_util.start_of_local_day(first)
        hours = ((last - first).days + 1) * 24
        for hour in range(hours):
            hour_start = start + timedelta(hours=hour)
            kwh = counters_on(first - ONE_DAY)[period]
            kwh += DAILY[period] * (hour + 1) / 24
            kwh -= replaced[period] if replaced else 0
            rows.append(StatisticData(start=hour_start, state=float(kwh), sum=0))
        async_import_statistics(
            hass,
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
        )
    await async_wait_recording_done(hass)


def expected_account(first: date, last: date) -> Account:
    """Return the same contract and usage, straight in the calculator."""
    start = date(2025, 7, 6)
    days = (last - first).days
    return Account(
        contracts=[
            Contract(
                supplier="EDP Comercial",
                start=start,
                closing_day=29,
                terms=[
                    DatedTerms(
                        valid_from=start,
                        terms=EDP_2026,
                        discount_until=date(2027, 9, 30),
                    )
                ],
                cav_rule=FeeRule.SKIP_PARTIAL_FIRST_BILL,
                dgeg_rule=FeeRule.SKIP_PARTIAL_FIRST_BILL,
                cav_on_own_invoice=True,
            )
        ],
        readings={
            day: {Period(p): kwh for p, kwh in counters_on(day).items()}
            for day in (first + timedelta(days=n) for n in range(days + 1))
        },
    )


def check_texts(result: Mapping[str, Any], texts: Mapping[str, Any]) -> None:
    """Check that everything on a screen has a text."""
    step = texts["step"][result["step_id"]]
    assert step["title"]
    if result["type"] is FlowResultType.MENU:
        assert set(result["menu_options"]) <= step["menu_options"].keys()
        return
    for key, field in result["data_schema"].schema.items():
        if isinstance(field, section):
            fields = {str(k) for k in field.schema.schema}
            assert fields == step["sections"][str(key)]["data"].keys()
        else:
            assert str(key) in step["data"]
    for error in (result["errors"] or {}).values():
        assert error in texts["error"]


class Screens:
    """Fill in setup screens like a person would."""

    def __init__(
        self, manager: Any, result: Mapping[str, Any], texts: Mapping[str, Any]
    ) -> None:
        """Start on the first screen."""
        self._manager = manager
        self._texts = texts
        self.result = result
        check_texts(result, texts)

    async def fill(self, step: str, data: dict[str, Any]) -> Mapping[str, Any]:
        """Fill in a screen and go to the next one."""
        assert self.result["step_id"] == step
        self.result = await self._manager.async_configure(
            self.result["flow_id"], dict(data)
        )
        if self.result["type"] in (FlowResultType.FORM, FlowResultType.MENU):
            check_texts(self.result, self._texts)
        return self.result

    def suggested(self) -> dict[str, Any]:
        """Return what is already filled in."""
        return {
            str(key): key.description["suggested_value"]
            for key in self.result["data_schema"].schema
            if key.description
        }


async def start_setup(hass: HomeAssistant) -> Screens:
    """Go through the setup until it asks for a starting point."""
    manager = hass.config_entries.flow
    screens = Screens(
        manager,
        await manager.async_init(DOMAIN, context={"source": SOURCE_USER}),
        TRANSLATIONS["config"],
    )
    await screens.fill("user", METER)
    await screens.fill("contract", CONTRACT)
    await screens.fill("prices", PRICES)
    await screens.fill("fees", screens.suggested())
    return screens


async def set_up(hass: HomeAssistant, option: str = "last_invoice") -> ConfigEntry:
    """Finish the setup with a starting point."""
    screens = await start_setup(hass)
    result = await screens.fill("starting_point", {"next_step_id": option})
    if option == "last_invoice":
        result = await screens.fill("last_invoice", invoice_input())
    elif option == "history":
        result = await screens.fill("history", {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert result["result"].state is ConfigEntryState.LOADED
    return result["result"]


async def open_subentry(
    hass: HomeAssistant, entry: ConfigEntry, kind: str, subentry_id: str | None = None
) -> Screens:
    """Open the screen to add or edit a contract, prices or an invoice."""
    context: dict[str, Any] = {"source": SOURCE_USER}
    if subentry_id is not None:
        context = {"source": "reconfigure", "subentry_id": subentry_id}
    manager = hass.config_entries.subentries
    result = await manager.async_init((entry.entry_id, kind), context=context)
    return Screens(manager, result, TRANSLATIONS["config_subentries"][kind])


def sensor(hass: HomeAssistant, key: str) -> Any:
    """Return the state of one of the integration's sensors."""
    [entry] = hass.config_entries.async_entries(DOMAIN)
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{key}"
    )
    assert entity_id is not None
    return hass.states.get(entity_id)


async def go_to(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, day: date, at: time = time(12)
) -> None:
    """Move the clock."""
    now = datetime.combine(day, at, dt_util.get_default_time_zone())
    freezer.move_to(now)
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


@pytest.fixture(autouse=True)
async def lisbon(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Be at a home in Lisbon where the meter works."""
    await hass.config.async_set_time_zone("Europe/Lisbon")
    freezer.move_to(datetime.combine(TODAY, time(12), dt_util.get_default_time_zone()))
    set_meter(hass, counters_on(TODAY))
    await hass.async_block_till_done()


async def test_from_the_last_invoice(hass: HomeAssistant) -> None:
    """The current bill shows right after the setup, starting from the invoice."""
    entry = await set_up(hass)
    assert {s.subentry_type for s in entry.subentries.values()} == {
        "contract",
        "invoice",
    }
    readings = expected_account(CLOSED, TODAY)
    current = readings.bill_on(TODAY)
    state = sensor(hass, "current_bill")
    assert D(state.state) == current.bill.total
    assert state.attributes["start"] == date(2026, 11, 30)
    assert state.attributes["end"] == date(2026, 12, 29)
    assert state.attributes["usage"] == pytest.approx(11.7 * 21, abs=0.01)
    assert state.attributes["unit_of_measurement"] == "EUR"
    assert state.attributes["last_reset"] == "2026-11-30T00:00:00+00:00"
    parts = ("energy", "power", "taxes_and_fees", "vat")
    assert sum(state.attributes[part] for part in parts) == pytest.approx(
        float(state.state)
    )
    # Only the invoice and today are known, so there is no full day to go by.
    assert sensor(hass, "last_bill").state == "unknown"


async def test_invoice_is_checked_against_history(hass: HomeAssistant) -> None:
    """Swapped or mistyped counters are caught before the setup finishes."""
    await add_history(hass, date(2026, 11, 20), TODAY - ONE_DAY)
    screens = await start_setup(hass)
    await screens.fill("starting_point", {"next_step_id": "last_invoice"})
    assert screens.suggested() == {"start": "2026-10-30", "end": "2026-11-29"}
    result = await screens.fill(
        "last_invoice", invoice_input() | {"counter_ponta": 400}
    )
    assert result["errors"] == {"base": "invoice_counters"}
    result = await screens.fill("last_invoice", invoice_input())
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_supplier_preset_is_suggested(hass: HomeAssistant) -> None:
    """Choosing EDP fills in how it bills the fees, and it is saved."""
    entry = await set_up(hass)
    [contract] = entry.get_subentries_of_type("contract")
    assert contract.data == CONTRACT | PRICES | EDP_FEES


async def test_from_history(hass: HomeAssistant) -> None:
    """Every bill that history covers is calculated, like the calculator does."""
    first = date(2026, 10, 10)
    await add_history(hass, first, TODAY - ONE_DAY)
    screens = await start_setup(hass)
    result = await screens.fill("starting_point", {"next_step_id": "history"})
    assert result["description_placeholders"] == {
        "first": "2026-10-10",
        "day": "2026-11-29",
        "counters": "- Vazio: 4000 kWh\n- Ponta: 4000 kWh\n- Cheias: 4000 kWh",
    }
    await screens.fill("history", {})
    await hass.async_block_till_done()

    account = expected_account(first, TODAY)
    assert D(sensor(hass, "last_bill").state) == account.last_bill(TODAY).bill.total
    assert D(sensor(hass, "current_bill").state) == account.bill_on(TODAY).bill.total
    projected = account.projected_bill(TODAY).bill.total
    assert D(sensor(hass, "projected_bill").state) == projected
    assert D(sensor(hass, "this_month").state) == account.month(TODAY).total
    assert sensor(hass, "last_bill").attributes["start"] == date(2026, 10, 30)
    assert sensor(hass, "last_bill").attributes["estimated"] is False
    assert "end" not in sensor(hass, "this_month").attributes


async def test_history_is_not_offered_without_any(hass: HomeAssistant) -> None:
    """The option to use history only shows when there is some."""
    screens = await start_setup(hass)
    assert screens.result["menu_options"] == ["last_invoice", "from_now"]


async def test_from_now(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Older readings are ignored, and the first bill is the next one."""
    await add_history(hass, date(2026, 10, 10), TODAY - ONE_DAY)
    await set_up(hass, "from_now")
    for key in ("current_bill", "projected_bill", "this_month", "last_bill"):
        assert sensor(hass, key).state == "unknown"
    # An unknown price must not be mistaken for free energy.
    assert sensor(hass, "energy_price_vazio").state == "unknown"
    # The contract is enough to know this one.
    power = sensor(hass, "power_price")
    assert power.state == "0.51198"
    assert power.attributes["unit_of_measurement"] == "EUR/d"

    day = TODAY
    while day < date(2026, 12, 30):
        set_meter(hass, counters_on(day))
        day += ONE_DAY
        await go_to(hass, freezer, day, time(0))
    assert float(sensor(hass, "current_bill").state) > 0
    assert sensor(hass, "current_bill").attributes["start"] == date(2026, 12, 30)


async def test_follows_the_meter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The bill goes up a few seconds after the meter does."""
    await set_up(hass)
    before = float(sensor(hass, "current_bill").state)
    counters = counters_on(TODAY)
    set_meter(hass, {**counters, "ponta": counters["ponta"] + 10})
    await hass.async_block_till_done()
    assert float(sensor(hass, "current_bill").state) == before
    freezer.tick(6)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    # 10 kWh at 0.1671 less 20%, plus IEC and 23% VAT, as it is past 200 kWh.
    assert float(sensor(hass, "current_bill").state) == pytest.approx(
        before + 10 * float(sensor(hass, "energy_price_ponta").state), abs=0.02
    )


async def test_keeps_a_reading_every_midnight(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Readings survive a restart, and an unavailable meter changes nothing."""
    entry = await set_up(hass)
    set_meter(hass, counters_on(TODAY))
    await go_to(hass, freezer, TODAY + ONE_DAY, time(0))
    midnight = expected_account(CLOSED, TODAY).bill_on(TODAY).bill
    saved = entry.runtime_data.readings
    assert saved[TODAY] == {Period(p): kwh for p, kwh in counters_on(TODAY).items()}

    for entity_id in SENSORS.values():
        hass.states.async_set(entity_id, "unavailable")
    await go_to(hass, freezer, TODAY + ONE_DAY, time(8))
    shown = sensor(hass, "current_bill")
    assert float(shown.state) > float(midnight.total)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.readings == {
        TODAY: {Period(p): kwh for p, kwh in counters_on(TODAY).items()}
    }
    assert D(sensor(hass, "current_bill").state) == midnight.total


async def test_missed_midnight_comes_from_history(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """If the meter is unavailable at midnight, statistics fill the gap."""
    entry = await set_up(hass)
    await add_history(hass, TODAY, TODAY)
    for entity_id in SENSORS.values():
        hass.states.async_set(entity_id, "unavailable")
    await go_to(hass, freezer, TODAY + ONE_DAY, time(0))
    assert TODAY not in entry.runtime_data.readings
    await go_to(hass, freezer, TODAY + ONE_DAY, time(0, 15))
    assert entry.runtime_data.readings[TODAY] == {
        Period(p): kwh for p, kwh in counters_on(TODAY).items()
    }


async def test_ignores_impossible_readings(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A meter that briefly shows zero doesn't ruin the bill."""
    entry = await set_up(hass)
    await go_to(hass, freezer, TODAY + ONE_DAY, time(0))
    before = sensor(hass, "current_bill").state

    issue = (DOMAIN, f"meter_went_back_{entry.entry_id}")
    for wrong in (0, 90000):
        set_meter(hass, dict.fromkeys(SENSORS, wrong))
        await go_to(hass, freezer, TODAY + ONE_DAY, time(9 if wrong else 8))
        assert sensor(hass, "current_bill").state == before
    assert issue not in issue_registry.issues
    await go_to(hass, freezer, TODAY + ONE_DAY * 2, time(0))
    assert issue in issue_registry.issues
    assert TODAY + ONE_DAY not in entry.runtime_data.readings

    set_meter(hass, counters_on(TODAY + ONE_DAY * 2))
    await go_to(hass, freezer, TODAY + ONE_DAY * 3, time(0))
    assert issue not in issue_registry.issues


async def test_replaced_meter(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Bills go on after a new meter, even if it is only noticed days later."""
    entry = await set_up(hass)
    await go_to(hass, freezer, TODAY + ONE_DAY, time(0))
    installed, noticed = TODAY + ONE_DAY, TODAY + ONE_DAY * 11
    # The new meter starts at 2 kWh, from what the old one last showed.
    replaced = {period: kwh - 2 for period, kwh in counters_on(TODAY).items()}

    def shown(day: date) -> dict[str, D]:
        return {p: kwh - replaced[p] for p, kwh in counters_on(day).items()}

    issue = (DOMAIN, f"meter_went_back_{entry.entry_id}")
    set_meter(hass, shown(installed))
    await go_to(hass, freezer, installed + ONE_DAY, time(0))
    assert issue in issue_registry.issues
    await add_history(hass, installed, noticed - ONE_DAY, replaced)
    set_meter(hass, shown(noticed))
    await go_to(hass, freezer, noticed)
    assert max(entry.runtime_data.readings) == TODAY

    screens = await open_subentry(hass, entry, "meter_change")
    suggested = screens.suggested()
    assert suggested == {"day": installed.isoformat()} | {
        f"old_counter_{period}": float(kwh)
        for period, kwh in counters_on(TODAY).items()
    }
    right = suggested | {f"new_counter_{period}": 2 for period in SENSORS}
    for wrong, errors in (
        ({"day": "2027-02-01"}, {"day": "meter_change_in_future"}),
        ({"day": "2026-12-10"}, {"base": "counters_went_down"}),
        ({"old_counter_ponta": 40000}, {"base": "meter_counters"}),
        # Only what the meter shows now tells that this is too much.
        ({"new_counter_ponta": 90}, {"base": "meter_counters"}),
    ):
        result = await screens.fill("meter_change", right | wrong)
        assert result["errors"] == errors
    result = await screens.fill("meter_change", right)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert issue not in issue_registry.issues
    # The days that were ignored are looked up again, but only this once.
    missed = {installed + ONE_DAY * n for n in range(10)}
    assert missed <= entry.runtime_data.readings.keys()
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    assert saved["checked_with"] == [installed.isoformat()]
    expected = expected_account(CLOSED, noticed)
    for key, bill in (
        ("current_bill", expected.bill_on(noticed)),
        ("projected_bill", expected.projected_bill(noticed)),
        ("last_bill", expected.last_bill(noticed)),
    ):
        state = sensor(hass, key)
        assert D(state.state) == bill.bill.total
        assert state.attributes["estimated"] is False

    # Midnight goes on as before, and the replacement can be corrected.
    set_meter(hass, shown(noticed + ONE_DAY))
    await go_to(hass, freezer, noticed + ONE_DAY * 2, time(0))
    assert max(entry.runtime_data.readings) == noticed + ONE_DAY * 2
    [change] = entry.get_subentries_of_type("meter_change")
    screens = await open_subentry(hass, entry, "meter_change")
    result = await screens.fill("meter_change", right)
    assert result["errors"] == {"base": "meter_changes_same_day"}
    screens = await open_subentry(hass, entry, "meter_change", change.subentry_id)
    assert screens.suggested() == right
    result = await screens.fill("meter_change", right)
    assert result["reason"] == "reconfigure_successful"

    # Without it the counters would have gone down.
    hass.config_entries.async_remove_subentry(entry, change.subentry_id)
    await hass.async_block_till_done()
    issues = {i.translation_key for i in issue_registry.issues.values()}
    assert "counters_went_down" in issues
    assert issues <= TRANSLATIONS["issues"].keys()


async def test_history_needs_every_counter(hass: HomeAssistant) -> None:
    """A day with only some of the counters isn't a reading."""
    await add_history(hass, date(2026, 12, 1), TODAY - ONE_DAY)
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=SENSORS["vazio"],
            unit_class="energy",
            unit_of_measurement="kWh",
        ),
        [
            StatisticData(
                start=dt_util.start_of_local_day(date(2026, 11, 20))
                - timedelta(hours=1),
                state=3900,
                sum=0,
            )
        ],
    )
    await async_wait_recording_done(hass)
    entry = await set_up(hass, "history")
    assert min(entry.runtime_data.readings) == date(2026, 12, 1)


async def test_older_contract_looks_further_back(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Adding the previous contract brings in the readings from its time."""
    await add_history(hass, date(2026, 10, 1), TODAY - ONE_DAY)
    screens = await start_setup(hass)
    await screens.fill("starting_point", {"next_step_id": "history"})
    await screens.fill("history", {})
    await hass.async_block_till_done()
    [entry] = hass.config_entries.async_entries(DOMAIN)
    [first] = entry.get_subentries_of_type("contract")

    async def edit(subentry_id: str | None, start: str) -> None:
        screens = await open_subentry(hass, entry, "contract", subentry_id)
        await screens.fill("contract", CONTRACT | {"start": start})
        await screens.fill("prices", PRICES)
        # What was changed before is kept, instead of the supplier's usual fees.
        fees = screens.suggested()
        await screens.fill("fees", fees | {"dgeg_rule": "by_day"})
        await hass.async_block_till_done()

    await edit(first.subentry_id, "2026-12-01")
    screens = await open_subentry(hass, entry, "contract", first.subentry_id)
    await screens.fill("contract", CONTRACT | {"start": "2026-12-01"})
    await screens.fill("prices", PRICES)
    assert screens.suggested() == EDP_FEES | {"dgeg_rule": "by_day"}

    key = f"{DOMAIN}.{entry.entry_id}"
    assert hass_storage[key]["data"]["checked_from"] == "2025-07-05"
    await edit(None, "2025-01-10")
    assert hass_storage[key]["data"]["checked_from"] == "2025-01-09"


async def test_history_skips_a_previous_meter(hass: HomeAssistant) -> None:
    """Counters from before a reset don't mix with the current ones."""
    await add_history(hass, date(2026, 12, 1), TODAY - ONE_DAY)
    old = dt_util.start_of_local_day(date(2026, 11, 10)) - timedelta(hours=1)
    for entity_id in SENSORS.values():
        async_import_statistics(
            hass,
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=None,
                source="recorder",
                statistic_id=entity_id,
                unit_class="energy",
                unit_of_measurement="kWh",
            ),
            [StatisticData(start=old, state=80000, sum=0)],
        )
    await async_wait_recording_done(hass)
    entry = await set_up(hass, "history")
    assert min(entry.runtime_data.readings) == date(2026, 12, 1)


async def test_switch_supplier(hass: HomeAssistant) -> None:
    """The old contract closes by itself, and both bills are right."""
    await add_history(hass, date(2026, 10, 10), TODAY - ONE_DAY)
    entry = await set_up(hass, "history")
    screens = await open_subentry(hass, entry, "contract")
    assert screens.suggested() == {"contracted_kva": "5.75", "tariff": "simples"}

    new = CONTRACT | {"supplier": "Galp", "start": "2026-12-11", "closing_day": 10}
    result = await screens.fill("contract", CONTRACT)
    assert result["errors"] == {"base": "contracts_same_day"}
    await screens.fill("contract", new)
    await screens.fill("prices", {"price_simples": 0.2, "power_per_day": 0.4})
    assert screens.suggested()["cav_rule"] == "by_day"
    result = await screens.fill("fees", screens.suggested())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    last, current = sensor(hass, "last_bill"), sensor(hass, "current_bill")
    assert (last.attributes["supplier"], last.attributes["end"]) == (
        "EDP Comercial",
        date(2026, 12, 10),
    )
    assert (current.attributes["supplier"], current.attributes["start"]) == (
        "Galp",
        date(2026, 12, 11),
    )
    assert current.attributes["end"] == date(2027, 1, 10)
    assert current.attributes["power"] == pytest.approx(10 * 0.4)


async def test_new_prices(hass: HomeAssistant) -> None:
    """New prices apply from their day, and belong to that day's contract."""
    await add_history(hass, date(2026, 11, 28), TODAY - ONE_DAY)
    entry = await set_up(hass)
    before = float(sensor(hass, "current_bill").state)
    screens = await open_subentry(hass, entry, "prices")
    when = {"contracted_kva": "5.75", "tariff": "simples"}
    for day, error in (
        ("2025-01-01", "prices_before_contract"),
        ("2025-07-06", "prices_on_contract_start"),
    ):
        result = await screens.fill("dates", when | {"valid_from": day})
        assert result["errors"] == {"valid_from": error}
    await screens.fill("dates", when | {"valid_from": "2026-12-15"})
    assert screens.suggested() == PRICES
    result = await screens.fill("prices", PRICES | {"power_per_day": 1.5203})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    # 6 days at one euro more, less 20% and with 23% VAT.
    after = float(sensor(hass, "current_bill").state)
    assert after - before == pytest.approx(6 * 0.8 * 1.23, abs=0.03)

    screens = await open_subentry(hass, entry, "prices")
    result = await screens.fill("dates", when | {"valid_from": "2026-12-15"})
    assert result["errors"] == {"base": "prices_same_day"}

    [prices] = entry.get_subentries_of_type("prices")
    screens = await open_subentry(hass, entry, "prices", prices.subentry_id)
    assert screens.suggested()["valid_from"] == "2026-12-15"
    await screens.fill("dates", when | {"valid_from": "2026-12-15"})
    assert screens.suggested()["power_per_day"] == 1.5203
    result = await screens.fill("prices", PRICES)
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert float(sensor(hass, "current_bill").state) == pytest.approx(before, abs=0.03)


async def test_low_power_asks_for_the_network_price(hass: HomeAssistant) -> None:
    """Up to 3.45 kVA the network part of the power price is needed."""
    entry = await set_up(hass)
    screens = await open_subentry(hass, entry, "prices")
    await screens.fill(
        "dates",
        {"valid_from": "2026-12-10", "contracted_kva": "3.45", "tariff": "bi_horario"},
    )
    fields = {str(key) for key in screens.result["data_schema"].schema}
    assert {"network_power_per_day", "price_vazio", "price_fora_de_vazio"} <= fields
    assert "price_simples" not in fields
    await screens.fill(
        "prices",
        {
            "price_vazio": 0.1,
            "price_fora_de_vazio": 0.2,
            "power_per_day": 0.3,
            "network_power_per_day": 0.2,
        },
    )
    await hass.async_block_till_done()
    assert float(sensor(hass, "current_bill").state) > 0
    prices = [
        float(sensor(hass, f"energy_price_{period}").state)
        for period in ("vazio", "ponta", "cheias")
    ]
    assert prices[0] < prices[1] == prices[2]
    # 0.20 with 6% VAT and 0.10 with 23%.
    assert float(sensor(hass, "power_price").state) == 0.335


async def test_invoice_corrects_and_compares(hass: HomeAssistant) -> None:
    """An invoice moves the following bill and shows how far off the total was."""
    await add_history(hass, date(2026, 10, 10), TODAY - ONE_DAY)
    entry = await set_up(hass, "history")
    screens = await open_subentry(hass, entry, "invoice")
    assert screens.suggested() == {"start": "2026-10-30", "end": "2026-11-29"}

    base = {"start": "2026-10-30", "end": "2026-11-28", "fees": {}}
    for wrong, errors in (
        ({"end": "2026-10-01"}, {"end": "invoice_dates"}),
        ({"end": "2027-01-10"}, {"end": "invoice_in_future"}),
        ({"counter_vazio": 4000}, {"base": "counters_incomplete"}),
        (
            {"counter_vazio": 4000, "counter_ponta": 400, "counter_cheias": 4000},
            {"base": "invoice_counters"},
        ),
    ):
        result = await screens.fill("invoice", base | wrong)
        assert result["errors"] == errors
    result = await screens.fill(
        "invoice", base | {"total": 90, "fees": {"cav_months": 0}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    last = sensor(hass, "last_bill")
    assert last.attributes["end"] == date(2026, 11, 28)
    assert last.attributes["invoice_total"] == 90
    assert last.attributes["difference"] == pytest.approx(float(last.state) - 90)
    assert last.attributes["taxes_and_fees"] < 1
    assert sensor(hass, "current_bill").attributes["start"] == CLOSED

    [invoice] = entry.get_subentries_of_type("invoice")
    screens = await open_subentry(hass, entry, "invoice", invoice.subentry_id)
    result = await screens.fill("invoice", base)
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert sensor(hass, "last_bill").attributes["invoice_total"] is None


async def test_wrong_sensors_are_rejected(hass: HomeAssistant) -> None:
    """Sensors must be different and measure energy."""
    hass.states.async_set("sensor.power", "300", {"unit_of_measurement": "W"})
    manager = hass.config_entries.flow
    screens = Screens(
        manager,
        await manager.async_init(DOMAIN, context={"source": SOURCE_USER}),
        TRANSLATIONS["config"],
    )
    result = await screens.fill(
        "user",
        METER | {"counter_ponta": SENSORS["vazio"], "counter_cheias": "sensor.power"},
    )
    assert result["errors"] == {
        "counter_ponta": "sensor_repeated",
        "counter_cheias": "sensor_not_energy",
    }


async def test_one_counter_meter(hass: HomeAssistant) -> None:
    """A meter with a single total, in Wh, only offers the single-rate tariff."""
    hass.states.async_set("sensor.meter_wh", "4088200", {"unit_of_measurement": "Wh"})
    manager = hass.config_entries.flow
    screens = Screens(
        manager,
        await manager.async_init(DOMAIN, context={"source": SOURCE_USER}),
        TRANSLATIONS["config"],
    )
    result = await screens.fill(
        "user",
        {
            "meter": "simples",
            "counter_simples": "sensor.meter_wh",
            "large_family": True,
        },
    )
    tariff = result["data_schema"].schema["tariff"]
    assert tariff.config["options"] == ["simples"]
    await screens.fill("contract", CONTRACT | {"supplier": "Outro"})
    await screens.fill("prices", PRICES)
    await screens.fill("fees", screens.suggested())
    result = await screens.fill("starting_point", {"next_step_id": "last_invoice"})
    result = await screens.fill(
        "last_invoice",
        {"start": "2026-10-30", "end": "2026-11-29", "counter_simples": 4000},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert float(sensor(hass, "energy_price_simples").state) > 0
    assert sensor(hass, "current_bill").attributes["usage"] == pytest.approx(88.2)


async def test_same_meter_twice(hass: HomeAssistant) -> None:
    """The same sensors can't be set up again."""
    await set_up(hass)
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await manager.async_configure(result["flow_id"], dict(METER))
    assert result["reason"] == "already_configured"
    assert result["reason"] in TRANSLATIONS["config"]["abort"]


async def test_replaced_sensors(hass: HomeAssistant) -> None:
    """The sensors can change without losing the readings."""
    entry = await set_up(hass)
    hass.states.async_set("sensor.new", "4100", {"unit_of_measurement": "kWh"})
    manager = hass.config_entries.flow
    result = await manager.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    screens = Screens(manager, result, TRANSLATIONS["config"])
    current = screens.suggested()
    assert current["counter_vazio"] == SENSORS["vazio"]
    result = await screens.fill(
        "reconfigure", current | {"counter_vazio": "sensor.new", "large_family": True}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data["sensors"]["vazio"] == "sensor.new"
    assert entry.runtime_data.readings[TODAY][Period.VAZIO] == 4100


async def test_renamed_sensor(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Changing a sensor's entity ID doesn't break anything."""
    hass.states.async_remove(SENSORS["vazio"])
    entity_registry.async_get_or_create(
        "sensor", "test", "vazio", suggested_object_id="meter_vazio"
    )
    set_meter(hass, counters_on(TODAY))
    entry = await set_up(hass)
    entity_registry.async_update_entity(
        SENSORS["vazio"], new_entity_id="sensor.off_peak"
    )
    await hass.async_block_till_done()
    assert entry.data["sensors"] == SENSORS | {"vazio": "sensor.off_peak"}
    assert entry.state is ConfigEntryState.LOADED


async def test_problems_show_in_repairs(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """Contradictions make the sensors unavailable and explain why."""
    entry = await set_up(hass)
    [contract] = entry.get_subentries_of_type("contract")
    hass.config_entries.async_remove_subentry(entry, contract.subentry_id)
    await hass.async_block_till_done()
    assert sensor(hass, "current_bill").state == "unavailable"
    issues = {i.translation_key for i in issue_registry.issues.values()}
    assert issues == {"no_contract", "invoice_outside_contract"}
    assert issues <= TRANSLATIONS["issues"].keys()

    # Fixing it can take more than one step: this one doesn't cover the invoice.
    for start in ("2026-12-10", CONTRACT["start"]):
        screens = await open_subentry(hass, entry, "contract")
        result = await screens.fill("contract", CONTRACT | {"start": start})
        assert not result["errors"]
    await screens.fill("prices", PRICES)
    await screens.fill("fees", screens.suggested())
    await hass.async_block_till_done()
    assert not issue_registry.issues
    assert float(sensor(hass, "current_bill").state) > 0


async def test_removing_deletes_the_readings(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """Nothing stays behind."""
    entry = await set_up(hass)
    await go_to(hass, freezer, TODAY + ONE_DAY, time(0))
    key = f"{DOMAIN}.{entry.entry_id}"
    assert TODAY.isoformat() in hass_storage[key]["data"]["readings"]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
    assert not hass.states.async_all(DOMAIN)


def test_languages_have_the_same_texts() -> None:
    """Nothing is left untranslated, and placeholders match."""

    def flatten(texts: Mapping[str, Any], path: str = "") -> dict[str, str]:
        flat = {}
        for key, value in texts.items():
            if isinstance(value, dict):
                flat |= flatten(value, f"{path}{key}.")
            else:
                flat[path + key] = value
        return flat

    folder = Path(__file__).parent.parent / "custom_components" / DOMAIN
    english = flatten(TRANSLATIONS)
    portuguese = flatten(json.loads((folder / "translations/pt.json").read_text()))
    assert english.keys() == portuguese.keys()
    for key, text in english.items():
        for placeholder in ("{name}", "{day}", "{first}", "{counters}", "{supplier}"):
            assert (placeholder in text) == (placeholder in portuguese[key]), key
