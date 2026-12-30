"""Check that the setup screens reach the browser, which needs them as JSON."""

from typing import Any

from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.fatura_da_eletricidade.const import DOMAIN

from .test_integration import (  # noqa: F401
    CLOSED,
    CONTRACT,
    METER,
    PRICES,
    SENSORS,
    TODAY,
    counters_on,
    invoice_input,
    lisbon,
    set_meter,
)


async def test_setup_and_every_button(
    recorder_mock: Recorder, hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Go through all the screens over HTTP."""
    assert await async_setup_component(hass, "config", {})
    client = await hass_client()

    async def post(path: str, data: dict[str, Any]) -> dict[str, Any]:
        response = await client.post(f"/api/config/config_entries/{path}", json=data)
        assert response.status == 200, await response.text()
        return await response.json()

    result = await post("flow", {"handler": DOMAIN})
    fields = {field["name"]: field for field in result["data_schema"]}
    assert fields["counter_ponta"]["visible"] == {
        "field": "meter",
        "operator": "in",
        "value": ["tri_horario"],
    }
    flow = f"flow/{result['flow_id']}"
    for data in (METER, CONTRACT, PRICES):
        result = await post(flow, data)
    result = await post(
        flow,
        {f["name"]: f["description"]["suggested_value"] for f in result["data_schema"]},
    )
    assert result["type"] == "menu"
    await post(flow, {"next_step_id": "last_invoice"})
    result = await post(flow, invoice_input())
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    [entry] = hass.config_entries.async_entries(DOMAIN)
    for kind, step in (
        ("contract", "contract"),
        ("prices", "dates"),
        ("invoice", "invoice"),
        ("meter_change", "meter_change"),
    ):
        result = await post("subentries/flow", {"handler": [entry.entry_id, kind]})
        assert (result["type"], result["step_id"]) == ("form", step)
