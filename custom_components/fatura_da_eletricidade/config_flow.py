"""Setup screens for Fatura da Eletricidade."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryData,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import Required, section
from homeassistant.helpers.selector import (
    BooleanSelector,
    DateSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .account import (
    ONE_DAY,
    Account,
    AccountError,
    Counters,
    FeeRule,
    Problem,
    expected_end,
)
from .billing import TAX_RULES, IndexKind, Period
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
    CONF_HISTORY_FROM,
    CONF_INDEX_LOSSES,
    CONF_INDEX_MARGIN,
    CONF_INDEX_OTHER_COSTS,
    CONF_LARGE_FAMILY,
    CONF_METER,
    CONF_NETWORK_POWER_PER_DAY,
    CONF_POWER_DISCOUNT,
    CONF_POWER_PER_DAY,
    CONF_PRICING,
    CONF_SENSORS,
    CONF_START,
    CONF_SUPPLIER,
    CONF_TARIFF,
    CONF_TOTAL,
    CONF_VALID_FROM,
    CONF_WHOLE_KWH_LIMIT,
    CONTRACTED_KVA,
    DEFAULT_FEES,
    DOMAIN,
    PERIODS,
    PRICING_FIXED,
    PRICINGS,
    SUBENTRY_CONTRACT,
    SUBENTRY_INVOICE,
    SUBENTRY_METER_CHANGE,
    SUBENTRY_PRICES,
    SUPPLIER_FEES,
    SUPPLIERS,
    TARIFFS,
    Schedule,
    counter_key,
    network_price_key,
    new_counter_key,
    old_counter_key,
    price_key,
)
from .coordinator import entry_records
from .market_data import omie_ready
from .readings import async_read_history, merge_history, read_counters
from .records import (
    Record,
    build_account,
    contract_on,
    is_indexed,
    prices_on,
    to_decimal,
)

TITLE = "Fatura da Eletricidade"
SECTION_FEES = "fees"

type Input = dict[str, Any]


def _number(unit: str | None = None, maximum: float | None = None) -> NumberSelector:
    """Return a field for a number that can't be negative."""
    config = NumberSelectorConfig(min=0, step="any", mode=NumberSelectorMode.BOX)
    if unit is not None:
        config["unit_of_measurement"] = unit
    if maximum is not None:
        config["max"] = maximum
    return NumberSelector(config)


def _choice(options: Iterable[str], translation_key: str) -> SelectSelector:
    """Return a field to choose between translated options."""
    return SelectSelector(
        SelectSelectorConfig(
            options=list(options),
            translation_key=translation_key,
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


def _power_choice() -> SelectSelector:
    """Return a field to choose the contracted power."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                {"value": kva, "label": f"{kva.replace('.', ',')} kVA"}
                for kva in CONTRACTED_KVA
            ],
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


ENERGY_SENSOR = EntitySelector(
    EntitySelectorConfig(
        filter=[
            {"domain": "sensor", "device_class": "energy"},
            {
                "domain": "sensor",
                "unit_of_measurement": [
                    UnitOfEnergy.WATT_HOUR,
                    UnitOfEnergy.KILO_WATT_HOUR,
                    UnitOfEnergy.MEGA_WATT_HOUR,
                ],
            },
        ]
    )
)


def _sensor_fields(schedules: Iterable[str]) -> dict[vol.Marker, Any]:
    """Return a field for each counter, shown for the meters that have it."""
    meters: dict[Period, list[str]] = {}
    for schedule in schedules:
        for period in PERIODS[schedule]:
            meters.setdefault(period, []).append(str(schedule))
    return {
        Required(
            counter_key(period),
            visible={"field": CONF_METER, "operator": "in", "value": having},
        ): ENERGY_SENSOR
        for period, having in meters.items()
    }


def _contract_schema(meter: str) -> vol.Schema:
    """Return the screen that identifies a contract."""
    return vol.Schema(
        {
            vol.Required(CONF_SUPPLIER): SelectSelector(
                SelectSelectorConfig(
                    options=list(SUPPLIERS),
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(CONF_START): DateSelector(),
            vol.Required(CONF_CONTRACTED_KVA): _power_choice(),
            vol.Required(CONF_TARIFF): _choice(TARIFFS[meter], "schedule"),
            vol.Required(CONF_PRICING, default=PRICING_FIXED): _choice(
                PRICINGS, "pricing"
            ),
            vol.Required(CONF_CLOSING_DAY): NumberSelector(
                NumberSelectorConfig(min=1, max=31, step=1, mode=NumberSelectorMode.BOX)
            ),
        }
    )


def _dates_schema(meter: str) -> vol.Schema:
    """Return the screen that says when new prices start and what they apply to."""
    return vol.Schema(
        {
            vol.Required(CONF_VALID_FROM): DateSelector(),
            vol.Required(CONF_CONTRACTED_KVA): _power_choice(),
            vol.Required(CONF_TARIFF): _choice(TARIFFS[meter], "schedule"),
            vol.Required(CONF_PRICING, default=PRICING_FIXED): _choice(
                PRICINGS, "pricing"
            ),
        }
    )


def _needs_network_price(contracted_kva: str) -> bool:
    """Return whether part of the power price pays reduced VAT."""
    rules = TAX_RULES[-1]
    return to_decimal(contracted_kva) <= rules.reduced_network_power_max_kva


def _prices_schema(data: Mapping[str, Any]) -> vol.Schema:
    """Return the screen for the prices of what was chosen before."""
    fields: dict[vol.Marker, Any] = {
        vol.Required(key): _number("€/kWh") for key in _energy_keys(data)
    }
    if is_indexed(data):
        fields |= {
            vol.Optional(CONF_INDEX_MARGIN): _number("€/kWh"),
            vol.Optional(CONF_INDEX_LOSSES): _number("%", 100),
            vol.Optional(CONF_INDEX_OTHER_COSTS): _number("€/kWh"),
        }
    fields[vol.Required(CONF_POWER_PER_DAY)] = _number("€/d")
    if _needs_network_price(data[CONF_CONTRACTED_KVA]):
        fields[vol.Required(CONF_NETWORK_POWER_PER_DAY)] = _number("€/d")
    return vol.Schema(
        fields
        | {
            vol.Optional(CONF_ENERGY_DISCOUNT): _number("%", 100),
            vol.Optional(CONF_POWER_DISCOUNT): _number("%", 100),
            vol.Optional(CONF_DISCOUNT_UNTIL): DateSelector(),
        }
    )


def _energy_keys(data: Mapping[str, Any]) -> list[str]:
    """Return the fields with a price for each period of the tariff."""
    key = network_price_key if is_indexed(data) else price_key
    return [key(period) for period in PERIODS[data[CONF_TARIFF]]]


def _unpriced(data: Input) -> Input:
    """Fill in the prices with zeros, to check dates before asking for them."""
    return dict.fromkeys(_energy_keys(data), 0) | {CONF_POWER_PER_DAY: 0} | data


def _pricing_errors(hass: HomeAssistant, data: Input) -> dict[str, str]:
    """Return why prices can't follow the market, if they were meant to."""
    if not is_indexed(data):
        return {}
    if (
        data[CONF_PRICING] == IndexKind.AVERAGE
        and data[CONF_TARIFF] != Schedule.SIMPLES
    ):
        return {CONF_PRICING: "average_needs_single_rate"}
    if not omie_ready(hass):
        return {CONF_PRICING: "omie_missing"}
    return {}


FEES_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CAV_RULE): _choice(FeeRule, "fee_rule"),
        vol.Required(CONF_DGEG_RULE): _choice(FeeRule, "fee_rule"),
        vol.Required(CONF_CAV_ON_OWN_INVOICE): BooleanSelector(),
        vol.Required(CONF_WHOLE_KWH_LIMIT): BooleanSelector(),
    }
)


def _invoice_schema(meter: str, *, starting_point: bool) -> vol.Schema:
    """Return the screen for an invoice. The first one needs the counters."""
    counter = vol.Required if starting_point else vol.Optional
    fields: dict[vol.Marker, Any] = {
        vol.Required(CONF_START): DateSelector(),
        vol.Required(CONF_END): DateSelector(),
    }
    fields |= {
        counter(counter_key(period)): _number(UnitOfEnergy.KILO_WATT_HOUR)
        for period in PERIODS[meter]
    }
    fields[vol.Optional(CONF_TOTAL)] = _number("€")
    if not starting_point:
        fields[vol.Required(SECTION_FEES)] = section(
            vol.Schema(
                {
                    vol.Optional(CONF_CAV_MONTHS): _number(),
                    vol.Optional(CONF_DGEG_MONTHS): _number(),
                }
            ),
            {"collapsed": True},
        )
    return vol.Schema(fields)


def _meter_change_schema(meter: str) -> vol.Schema:
    """Return the screen for a new meter. Most start from zero."""
    fields: dict[vol.Marker, Any] = {vol.Required(CONF_DAY): DateSelector()}
    fields |= {
        vol.Required(old_counter_key(period)): _number(UnitOfEnergy.KILO_WATT_HOUR)
        for period in PERIODS[meter]
    }
    fields |= {
        vol.Required(new_counter_key(period), default=0): _number(
            UnitOfEnergy.KILO_WATT_HOUR
        )
        for period in PERIODS[meter]
    }
    return vol.Schema(fields)


def _invoice_errors(meter: str, data: Input) -> dict[str, str]:
    """Return what is wrong with an invoice on its own."""
    given = [counter_key(period) in data for period in PERIODS[meter]]
    if any(given) and not all(given):
        return {"base": "counters_incomplete"}
    if data[CONF_END] < data[CONF_START]:
        return {CONF_END: Problem.INVOICE_DATES.value}
    if date.fromisoformat(data[CONF_END]) > dt_util.now().date():
        return {CONF_END: "invoice_in_future"}
    return {}


def _invoice_title(data: Input) -> str:
    """Return a name for an invoice that reads the same in every language."""
    return f"{data[CONF_START]} → {data[CONF_END]}"


def _contract_title(data: Input) -> str:
    """Return a name for a contract that reads the same in every language."""
    return f"{data[CONF_SUPPLIER]} ({data[CONF_START]})"


def _problem(
    settings: Mapping[str, Any],
    records: Iterable[Record],
    readings: Mapping[date, Counters],
) -> Problem | None:
    """Return why the bills couldn't be worked out, if that is the case."""
    try:
        build_account(settings, records, readings)
    except AccountError as err:
        return err.problem
    return None


class ContractScreens:
    """The screens for a contract, shared by the first setup and later switches."""

    hass: HomeAssistant
    _meter: str
    _suggested: Mapping[str, Any]

    def __init__(self) -> None:
        """Start with an empty contract."""
        super().__init__()
        self._contract: Input = {}
        self._prices: Input = {}
        self._suggested = {}

    def _contract_errors(self, data: Input) -> dict[str, str]:
        """Return why a contract doesn't fit with everything else."""
        raise NotImplementedError

    async def _async_contract_done(self, data: Input) -> Any:
        """Continue once the contract is complete."""
        raise NotImplementedError

    async def async_step_contract(self, user_input: Input | None = None) -> Any:
        """Ask who the supplier is and what was agreed."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_SUPPLIER] = user_input[CONF_SUPPLIER].strip()
            if not user_input[CONF_SUPPLIER]:
                errors[CONF_SUPPLIER] = "supplier_missing"
            else:
                errors = _pricing_errors(
                    self.hass, user_input
                ) or self._contract_errors(DEFAULT_FEES | _unpriced(user_input))
            if not errors:
                self._contract = user_input
                return await self.async_step_prices()
        return self.async_show_form(
            step_id="contract",
            data_schema=self.add_suggested_values_to_schema(
                _contract_schema(self._meter), user_input or self._suggested
            ),
            errors=errors,
        )

    async def async_step_prices(self, user_input: Input | None = None) -> Any:
        """Ask for the contract's prices."""
        if user_input is not None:
            self._prices = user_input
            return await self.async_step_fees()
        return self.async_show_form(
            step_id="prices",
            data_schema=self.add_suggested_values_to_schema(
                _prices_schema(self._contract), self._suggested
            ),
        )

    async def async_step_fees(self, user_input: Input | None = None) -> Any:
        """Ask how the supplier bills the monthly fees."""
        if user_input is not None:
            return await self._async_contract_done(
                self._contract | self._prices | user_input
            )
        supplier = self._contract[CONF_SUPPLIER]
        suggested = SUPPLIER_FEES.get(supplier, DEFAULT_FEES)
        if self._suggested.get(CONF_SUPPLIER) == supplier:
            suggested = suggested | {
                key: self._suggested[key] for key in suggested if key in self._suggested
            }
        return self.async_show_form(
            step_id="fees",
            data_schema=self.add_suggested_values_to_schema(FEES_SCHEMA, suggested),
            description_placeholders={"supplier": supplier},
        )


class FaturaConfigFlow(ContractScreens, ConfigFlow, domain=DOMAIN):
    """Set up a home's meter, its contract and where to start from."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with nothing filled in."""
        super().__init__()
        self._settings: Input = {}
        self._complete: Input = {}
        self._history: dict[date, Counters] = {}

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return what can be added after the setup."""
        return {
            SUBENTRY_CONTRACT: ContractFlow,
            SUBENTRY_PRICES: PricesFlow,
            SUBENTRY_INVOICE: InvoiceFlow,
            SUBENTRY_METER_CHANGE: MeterChangeFlow,
        }

    @property
    def _meter(self) -> str:
        """Return the kind of meter."""
        return self._settings[CONF_METER]

    async def async_step_user(
        self, user_input: Input | None = None
    ) -> ConfigFlowResult:
        """Ask for the meter's sensors."""
        errors: dict[str, str] = {}
        if user_input is not None:
            sensors, errors = self._sensors(user_input[CONF_METER], user_input)
            if not errors:
                self._async_abort_entries_match({CONF_SENSORS: sensors})
                self._settings = {
                    CONF_METER: user_input[CONF_METER],
                    CONF_SENSORS: sensors,
                    CONF_LARGE_FAMILY: user_input[CONF_LARGE_FAMILY],
                }
                return await self.async_step_contract()
        schema = vol.Schema(
            {
                vol.Required(CONF_METER, default=Schedule.TRI_HORARIO.value): _choice(
                    Schedule, "meter"
                )
            }
            | _sensor_fields(Schedule)
            | {vol.Required(CONF_LARGE_FAMILY, default=False): BooleanSelector()}
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: Input | None = None
    ) -> ConfigFlowResult:
        """Change the sensors, but not the kind of meter the readings are from."""
        entry = self._get_reconfigure_entry()
        meter = entry.data[CONF_METER]
        errors: dict[str, str] = {}
        if user_input is not None:
            sensors, errors = self._sensors(meter, user_input)
            if not errors:
                return self.async_update_and_abort(
                    entry,
                    data_updates={
                        CONF_SENSORS: sensors,
                        CONF_LARGE_FAMILY: user_input[CONF_LARGE_FAMILY],
                    },
                )
        schema = vol.Schema(
            {
                vol.Required(counter_key(period)): ENERGY_SENSOR
                for period in PERIODS[meter]
            }
            | {vol.Required(CONF_LARGE_FAMILY): BooleanSelector()}
        )
        current = {
            counter_key(Period(period)): entity_id
            for period, entity_id in entry.data[CONF_SENSORS].items()
        } | {CONF_LARGE_FAMILY: entry.data[CONF_LARGE_FAMILY]}
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or current
            ),
            errors=errors,
        )

    def _sensors(
        self, meter: str, user_input: Input
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Return the chosen sensors and what is wrong with them."""
        sensors: dict[str, str] = {}
        errors: dict[str, str] = {}
        for period in PERIODS[meter]:
            key = counter_key(period)
            entity_id = user_input[key]
            if entity_id in sensors.values():
                errors[key] = "sensor_repeated"
            state = self.hass.states.get(entity_id)
            unit = state and state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
            if unit not in EnergyConverter.VALID_UNITS:
                errors[key] = "sensor_not_energy"
            sensors[period.value] = entity_id
        return sensors, errors

    def _contract_errors(self, data: Input) -> dict[str, str]:
        """Return why the first contract can't be right."""
        problem = _problem(self._settings, [self._record(data)], {})
        return {"base": problem.value} if problem else {}

    @staticmethod
    def _record(contract: Input) -> Record:
        """Return the first contract as if it had been saved."""
        return Record(record_id="", kind=SUBENTRY_CONTRACT, data=contract)

    async def _async_contract_done(self, data: Input) -> ConfigFlowResult:
        """Look up the readings Home Assistant already has, and go on."""
        self._complete = data
        today = dt_util.now().date()
        first = max(
            date.fromisoformat(data[CONF_START]) - ONE_DAY, TAX_RULES[0].valid_from
        )
        sensors = self._settings[CONF_SENSORS]
        history = await async_read_history(self.hass, sensors, first, today - ONE_DAY)
        now = read_counters(self.hass, sensors)
        self._history = merge_history({today: now} if now else {}, history)
        return await self.async_step_starting_point()

    async def async_step_starting_point(
        self, user_input: Input | None = None
    ) -> ConfigFlowResult:
        """Choose where the first bill's readings come from."""
        found = any(day < dt_util.now().date() for day in self._history)
        options = ["last_invoice", *(["history"] if found else []), "from_now"]
        return self.async_show_menu(step_id="starting_point", menu_options=options)

    async def async_step_last_invoice(
        self, user_input: Input | None = None
    ) -> ConfigFlowResult:
        """Start from the dates and counters on the last invoice."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _invoice_errors(self._meter, user_input)
            if not errors:
                invoice = Record(
                    record_id="invoice", kind=SUBENTRY_INVOICE, data=user_input
                )
                records = [self._record(self._complete), invoice]
                if problem := _problem(self._settings, records, self._history):
                    errors["base"] = problem.value
            if not errors:
                return self._create(
                    invoice=ConfigSubentryData(
                        data=user_input,
                        subentry_type=SUBENTRY_INVOICE,
                        title=_invoice_title(user_input),
                        unique_id=None,
                    )
                )
        start, end = self._last_period()
        return self.async_show_form(
            step_id="last_invoice",
            data_schema=self.add_suggested_values_to_schema(
                _invoice_schema(self._meter, starting_point=True),
                user_input
                or {CONF_START: start.isoformat(), CONF_END: end.isoformat()},
            ),
            errors=errors,
        )

    async def async_step_history(
        self, user_input: Input | None = None
    ) -> ConfigFlowResult:
        """Show the readings that were found before using them."""
        if user_input is not None:
            return self._create()
        _, closing = self._last_period()
        first = min(self._history)
        shown = min(max(closing, first), max(self._history))
        counters = self._account().counters_on(shown)
        return self.async_show_form(
            step_id="history",
            data_schema=vol.Schema({}),
            description_placeholders={
                "first": first.isoformat(),
                "day": shown.isoformat(),
                "counters": "\n".join(
                    f"- {period.value.replace('_', ' ').capitalize()}: {kwh:.0f} kWh"
                    for period, kwh in counters.items()
                ),
            },
        )

    async def async_step_from_now(
        self, user_input: Input | None = None
    ) -> ConfigFlowResult:
        """Ignore older readings, so the first bill is the next one."""
        return self._create(history_from=dt_util.now().date())

    def _account(self) -> Account:
        """Return the account with the readings found."""
        return build_account(
            self._settings, [self._record(self._complete)], self._history
        )

    def _last_period(self) -> tuple[date, date]:
        """Return when the last bill should have started and closed."""
        today = dt_util.now().date()
        start = date.fromisoformat(self._complete[CONF_START])
        closing_day = int(self._complete[CONF_CLOSING_DAY])
        end = expected_end(start, closing_day)
        while (following := expected_end(end + ONE_DAY, closing_day)) < today:
            start, end = end + ONE_DAY, following
        return start, min(end, today)

    def _create(
        self,
        *,
        invoice: ConfigSubentryData | None = None,
        history_from: date | None = None,
    ) -> ConfigFlowResult:
        """Finish the setup."""
        subentries = [
            ConfigSubentryData(
                data=self._complete,
                subentry_type=SUBENTRY_CONTRACT,
                title=_contract_title(self._complete),
                unique_id=None,
            )
        ]
        if invoice is not None:
            subentries.append(invoice)
        return self.async_create_entry(
            title=TITLE,
            data=self._settings
            | {CONF_HISTORY_FROM: history_from and history_from.isoformat()},
            subentries=subentries,
        )


class RecordFlow(ConfigSubentryFlow):
    """Add or edit a contract, a set of prices, an invoice or a new meter."""

    def __init__(self) -> None:
        """Pick an ID to check new data with before it is saved."""
        super().__init__()
        self._new_id = uuid.uuid4().hex

    @property
    def _meter(self) -> str:
        """Return the kind of meter."""
        return self._get_entry().data[CONF_METER]

    @property
    def _editing(self) -> Mapping[str, Any] | None:
        """Return what is being edited, or nothing when adding."""
        if self.source != SOURCE_RECONFIGURE:
            return None
        return self._get_reconfigure_subentry().data

    @property
    def _record_id(self) -> str:
        """Return the ID of what is being added or edited."""
        if self.source != SOURCE_RECONFIGURE:
            return self._new_id
        return self._get_reconfigure_subentry().subentry_id

    @property
    def _others(self) -> list[Record]:
        """Return everything saved except what is being edited."""
        return [
            record
            for record in entry_records(self._get_entry())
            if record.record_id != self._record_id
        ]

    @property
    def _readings(self) -> Mapping[date, Counters]:
        """Return the meter's readings."""
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return {}
        return entry.runtime_data.readings

    def _errors(
        self, data: Input, readings: Mapping[date, Counters] | None = None
    ) -> dict[str, str]:
        """Return the problem the new data causes, if any.

        A problem that was already there doesn't count, or it couldn't be fixed
        in more than one step.
        """
        entry = self._get_entry()
        record = Record(record_id=self._record_id, kind=self._subentry_type, data=data)
        if readings is None:
            readings = self._readings
        problem = _problem(entry.data, [*self._others, record], readings)
        if problem is None or problem is _problem(
            entry.data, entry_records(entry), self._readings
        ):
            return {}
        return {"base": problem.value}

    def _save(self, title: str, data: Input) -> SubentryFlowResult:
        """Save the new data."""
        if self.source != SOURCE_RECONFIGURE:
            return self.async_create_entry(title=title, data=data)
        return self.async_update_and_abort(
            self._get_entry(),
            self._get_reconfigure_subentry(),
            title=title,
            data=data,
        )


class ContractFlow(ContractScreens, RecordFlow):
    """Switch supplier, or correct a contract."""

    async def async_step_user(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Suggest what usually stays the same after a switch."""
        records = entry_records(self._get_entry())
        prices = prices_on(records, dt_util.now().date())
        if prices is not None:
            self._suggested = {
                key: prices[key] for key in (CONF_CONTRACTED_KVA, CONF_TARIFF)
            }
        return await self.async_step_contract()

    async def async_step_reconfigure(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Edit a contract."""
        self._suggested = self._get_reconfigure_subentry().data
        return await self.async_step_contract()

    def _contract_errors(self, data: Input) -> dict[str, str]:
        """Return why the contract doesn't fit with the others."""
        return self._errors(data)

    async def _async_contract_done(self, data: Input) -> SubentryFlowResult:
        """Save the contract."""
        return self._save(_contract_title(data), data)


class PricesFlow(RecordFlow):
    """Add new prices to a contract, or correct them."""

    def __init__(self) -> None:
        """Start with nothing filled in."""
        super().__init__()
        self._dates: Input = {}

    async def async_step_user(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Add prices."""
        return await self.async_step_dates()

    async def async_step_reconfigure(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Edit prices."""
        return await self.async_step_dates()

    async def async_step_dates(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Ask when the prices start."""
        errors: dict[str, str] = {}
        if user_input is not None:
            day = date.fromisoformat(user_input[CONF_VALID_FROM])
            contract = contract_on(self._others, day)
            if contract is None:
                errors[CONF_VALID_FROM] = "prices_before_contract"
            elif contract.data[CONF_START] == user_input[CONF_VALID_FROM]:
                errors[CONF_VALID_FROM] = "prices_on_contract_start"
            else:
                data = user_input | {CONF_CONTRACT: contract.record_id}
                errors = _pricing_errors(self.hass, data) or self._errors(
                    _unpriced(data)
                )
                if not errors:
                    self._dates = data
                    return await self.async_step_prices()
        suggested = user_input or self._editing
        if suggested is None:
            suggested = {
                key: value
                for key, value in self._current(dt_util.now().date()).items()
                if key in (CONF_CONTRACTED_KVA, CONF_TARIFF, CONF_PRICING)
            }
        return self.async_show_form(
            step_id="dates",
            data_schema=self.add_suggested_values_to_schema(
                _dates_schema(self._meter), suggested
            ),
            errors=errors,
        )

    async def async_step_prices(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Ask for the prices, starting from the ones they replace."""
        if user_input is not None:
            data = self._dates | user_input
            return self._save(data[CONF_VALID_FROM], data)
        day = date.fromisoformat(self._dates[CONF_VALID_FROM])
        return self.async_show_form(
            step_id="prices",
            data_schema=self.add_suggested_values_to_schema(
                _prices_schema(self._dates),
                self._editing or self._current(day),
            ),
        )

    def _current(self, day: date) -> Mapping[str, Any]:
        """Return the prices that would otherwise apply on a day."""
        return prices_on(self._others, day) or {}


class InvoiceFlow(RecordFlow):
    """Add an invoice to correct a bill and compare it, or edit one."""

    async def async_step_user(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Add an invoice."""
        return await self.async_step_invoice()

    async def async_step_reconfigure(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Edit an invoice."""
        return await self.async_step_invoice()

    async def async_step_invoice(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Ask for what the invoice says."""
        errors: dict[str, str] = {}
        if user_input is not None:
            fees = user_input[SECTION_FEES]
            data = {k: v for k, v in user_input.items() if k != SECTION_FEES} | fees
            errors = _invoice_errors(self._meter, data) or self._errors(data)
            if not errors:
                return self._save(_invoice_title(data), data)
        return self.async_show_form(
            step_id="invoice",
            data_schema=self.add_suggested_values_to_schema(
                _invoice_schema(self._meter, starting_point=False),
                user_input or self._suggested_invoice(),
            ),
            errors=errors,
        )

    def _suggested_invoice(self) -> Mapping[str, Any]:
        """Return the invoice being edited, or the dates of the last bill."""
        if (editing := self._editing) is not None:
            return {**editing, SECTION_FEES: editing}
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED or not (
            figures := entry.runtime_data.data
        ):
            return {}
        if figures.last is None or figures.last.invoice is not None:
            return {}
        return {
            CONF_START: figures.last.start.isoformat(),
            CONF_END: figures.last.end.isoformat(),
        }


class MeterChangeFlow(RecordFlow):
    """Say that the meter was replaced, or correct what was said."""

    async def async_step_user(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Add a new meter."""
        return await self.async_step_meter_change()

    async def async_step_reconfigure(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Edit a new meter."""
        return await self.async_step_meter_change()

    async def async_step_meter_change(
        self, user_input: Input | None = None
    ) -> SubentryFlowResult:
        """Ask what both meters showed when they were swapped."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if date.fromisoformat(user_input[CONF_DAY]) > dt_util.now().date():
                errors[CONF_DAY] = "meter_change_in_future"
            else:
                errors = self._errors(user_input, self._readings_now())
            if not errors:
                return self._save(user_input[CONF_DAY], user_input)
        return self.async_show_form(
            step_id="meter_change",
            data_schema=self.add_suggested_values_to_schema(
                _meter_change_schema(self._meter),
                user_input or self._editing or self._last_reading(),
            ),
            errors=errors,
        )

    def _readings_now(self) -> dict[date, Counters]:
        """Return the readings with what the meter shows now as today's.

        It may have been ignored until now for being lower than the old meter's.
        """
        today = dt_util.now().date()
        readings = {day: kwh for day, kwh in self._readings.items() if day != today}
        if now := read_counters(self.hass, self._get_entry().data[CONF_SENSORS]):
            readings[today] = now
        return readings

    def _last_reading(self) -> Mapping[str, Any]:
        """Suggest the last reading that made sense, which was the old meter's."""
        if not (readings := self._readings):
            return {}
        last = max(readings)
        day = min(last + ONE_DAY, dt_util.now().date())
        return {CONF_DAY: day.isoformat()} | {
            old_counter_key(period): float(kwh)
            for period, kwh in readings[last].items()
        }
