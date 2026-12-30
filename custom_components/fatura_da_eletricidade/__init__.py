"""Portuguese electricity bills in Home Assistant."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import FaturaConfigEntry, FaturaCoordinator
from .market_data import MarketData
from .readings import Readings

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: FaturaConfigEntry) -> bool:
    """Set up a home's electricity bills."""
    coordinator = FaturaCoordinator(hass, entry)
    await coordinator.async_start()
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_entry_changed))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FaturaConfigEntry) -> bool:
    """Stop following the meter."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: FaturaConfigEntry) -> None:
    """Delete everything that was saved."""
    await Readings(hass, entry.entry_id).async_remove()
    await MarketData(hass, entry.entry_id, {}).async_remove()


async def _async_entry_changed(hass: HomeAssistant, entry: FaturaConfigEntry) -> None:
    """Start again when a contract, a price, an invoice or a setting changes."""
    hass.config_entries.async_schedule_reload(entry.entry_id)
