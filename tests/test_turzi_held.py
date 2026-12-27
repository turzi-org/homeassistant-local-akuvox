# SPDX-FileCopyrightText: 2026 Turzi
# SPDX-License-Identifier: Apache-2.0

"""A panel whose relays and inputs Turzi Access holds (turzi-apps#3810)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pylocal_akuvox import DeviceInfo

from custom_components.local_akuvox.const import (
    ACTIONURL_KEYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from custom_components.local_akuvox.coordinator import (
    AkuvoxDataUpdateCoordinator,
    held_by_turzi,
)

WEBHOOK_ID = "abc123"
OURS = f"http://10.0.1.11:8123/api/webhook/{WEBHOOK_ID}?event=relay_a_triggered"
TURZIS = "http://10.0.1.40:8090/akuvox/event?event=relay_triggered&mac=$mac&n=1"
TURZIS_INPUT = "http://10.0.1.40:8090/akuvox/event?event=input_triggered&mac=$mac&n=1"
NODE_RED = "http://10.0.1.11:1880/relay_a"
RELAY_A = ACTIONURL_KEYS["RelayATriggered"]
INPUT_A = ACTIONURL_KEYS["InputATriggered"]
CODE = ACTIONURL_KEYS["ValidCodeEntered"]


def _device(info: DeviceInfo, relay_status: dict[str, Any], config: Any) -> AsyncMock:
    device = AsyncMock()
    device._http = MagicMock()
    device._http.get = AsyncMock(return_value={"data": {"InputA": 1}})
    device.get_info = AsyncMock(return_value=info)
    device.get_relay_status = AsyncMock(return_value=relay_status)
    device.get_device_config = AsyncMock(return_value=config)
    device.list_users = AsyncMock(return_value=[])
    return device


def test_only_turzis_own_url_on_a_relay_or_input_is_a_hold(
    mock_device_config_factory: Any,
) -> None:
    f = mock_device_config_factory
    assert held_by_turzi(f(**{RELAY_A: TURZIS}))
    assert held_by_turzi(f(**{INPUT_A: TURZIS_INPUT}))
    # Turzi's query is Turzi's at any address: a controller that moved.
    moved = TURZIS.replace("10.0.1.40:8090", "192.168.1.9:80")
    assert held_by_turzi(f(**{RELAY_A: moved}))
    # Anyone else's is not: this webhook, Node-RED, an installer (QA Reader 4).
    assert not held_by_turzi(f(**{RELAY_A: OURS}))
    assert not held_by_turzi(f(**{RELAY_A: NODE_RED}))
    assert not held_by_turzi(f())
    # Turzi's query on the wrong key is not this key's: relay B's on relay A.
    assert not held_by_turzi(f(**{RELAY_A: TURZIS.replace("n=1", "n=2")}))
    # Nor a Turzi URL on a code key: codes are not what is polled.
    assert not held_by_turzi(f(**{CODE: TURZIS}))


async def test_a_held_panel_is_not_polled_and_its_relays_have_no_state(
    hass: HomeAssistant,
    mock_device_info: DeviceInfo,
    mock_relay_status: dict[str, Any],
    mock_device_config_factory: Any,
) -> None:
    device = _device(
        mock_device_info,
        mock_relay_status,
        mock_device_config_factory(**{RELAY_A: TURZIS}),
    )
    coordinator = AkuvoxDataUpdateCoordinator(hass=hass, device=device)

    data = await coordinator._async_update_data()
    assert coordinator.turzi_held
    # Same relays, so the same entities; no state, never the one just polled.
    assert set(data.relay_status) == set(mock_relay_status)
    assert all(v is None for v in data.relay_status.values())
    assert data.input_status == {}
    assert coordinator.update_interval == timedelta(hours=1)

    # Later updates read the config (to notice it given back),
    # and nothing of relays or inputs.
    device.get_relay_status.reset_mock()
    device._http.get.reset_mock()
    await coordinator._async_update_data()
    device.get_relay_status.assert_not_awaited()
    device._http.get.assert_not_awaited()
    assert device.get_device_config.await_count == 2
    # Users are still read: everything but relays and inputs goes on.
    coordinator._last_user_fetch = None
    device.list_users.reset_mock()
    await coordinator._async_update_data()
    device.list_users.assert_awaited()

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN,
        f"turzi_access_holds_{mock_device_info.mac_address.lower().replace(':', '')}",
    )
    assert issue is not None and issue.translation_key == "turzi_access_holds"


async def test_a_panel_given_back_is_polled_again_and_the_note_goes(
    hass: HomeAssistant,
    mock_device_info: DeviceInfo,
    mock_relay_status: dict[str, Any],
    mock_device_config_factory: Any,
) -> None:
    device = _device(
        mock_device_info,
        mock_relay_status,
        mock_device_config_factory(**{RELAY_A: TURZIS}),
    )
    coordinator = AkuvoxDataUpdateCoordinator(hass=hass, device=device)
    await coordinator._async_update_data()

    device.get_device_config = AsyncMock(
        return_value=mock_device_config_factory(**{RELAY_A: OURS})
    )
    await coordinator._async_update_data()
    assert not coordinator.turzi_held
    assert coordinator.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)
    assert not ir.async_get(hass).issues

    data = await coordinator._async_update_data()
    device.get_relay_status.assert_awaited()
    assert data.relay_status == mock_relay_status


async def test_a_panel_nobody_holds_is_polled_as_before(
    hass: HomeAssistant,
    mock_device_info: DeviceInfo,
    mock_relay_status: dict[str, Any],
    mock_device_config_factory: Any,
) -> None:
    device = _device(
        mock_device_info,
        mock_relay_status,
        mock_device_config_factory(**{RELAY_A: OURS}),
    )
    coordinator = AkuvoxDataUpdateCoordinator(hass=hass, device=device)
    data = await coordinator._async_update_data()
    assert not coordinator.turzi_held
    assert data.relay_status == mock_relay_status
    assert coordinator.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)
    assert not ir.async_get(hass).issues


async def test_its_inputs_go_unavailable_and_its_relays_stay_commandable_with_no_state(
    hass: HomeAssistant,
    mock_config_entry_data_none: dict[str, Any],
    mock_akuvox_device: AsyncMock,
    mock_device_config_factory: Any,
) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import MOCK_MAC

    mock_akuvox_device.get_device_config.return_value = mock_device_config_factory(
        **{RELAY_A: TURZIS}
    )
    mock_akuvox_device._http.get.return_value = {"InputA": 1, "InputB": 1}
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_config_entry_data_none, unique_id=MOCK_MAC
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        hass.states.get("binary_sensor.testlab_intercom_input_a").state == "unavailable"
    )
    assert (
        hass.states.get("binary_sensor.testlab_intercom_input_b").state == "unavailable"
    )
    # No state, never the one polled at setup: that would freeze.
    assert hass.states.get("lock.testlab_intercom_front_gate").state == "unknown"
    assert (
        hass.states.get("switch.testlab_intercom_front_gate_switch").state == "unknown"
    )
    # Still opens the door: Home Assistant keeps the road it has (Architect, 27/12).
    calls_before = (
        mock_akuvox_device.trigger_relay.await_count
        + mock_akuvox_device._http.get.await_count
    )
    await hass.services.async_call(
        "lock",
        "unlock",
        {"entity_id": "lock.testlab_intercom_front_gate"},
        blocking=True,
    )
    assert (
        mock_akuvox_device.trigger_relay.await_count
        + mock_akuvox_device._http.get.await_count
        > calls_before
    )
    # Codes and the rest of the panel keep going.
    assert hass.states.get("event.testlab_intercom_access_event") is not None


async def test_a_relay_known_before_turzi_takes_it_forgets_its_state(
    hass: HomeAssistant,
    mock_config_entry_data_none: dict[str, Any],
    mock_akuvox_device: AsyncMock,
    mock_device_config_factory: Any,
) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import MOCK_MAC

    # This entry has no webhook, so nothing on the relay keys: nobody holds them.
    mock_akuvox_device.get_device_config.return_value = mock_device_config_factory()
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_config_entry_data_none, unique_id=MOCK_MAC
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    switch = "switch.testlab_intercom_front_gate_switch"
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(switch).state in ("on", "off")

    mock_akuvox_device.get_device_config.return_value = mock_device_config_factory(
        **{RELAY_A: TURZIS}
    )
    coordinator.request_config_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    # Never the last state polled: it would freeze while Turzi Access holds it.
    assert hass.states.get(switch).state == "unknown"
    assert hass.states.get("lock.testlab_intercom_front_gate").state == "unknown"


# The query Turzi's controller writes on each relay and input key: a
# contract with turzi-apps (infra/access-controller
# test_contact_query_contract.py pins the same table, Architect 27/12).
# Change both, in both repositories, or polling silently comes back.
CONTROLLER_QUERIES = {
    "RelayATriggered": "event=relay_triggered&mac=$mac&n=1",
    "RelayAClosed": "event=relay_closed&mac=$mac&n=1",
    "RelayBTriggered": "event=relay_triggered&mac=$mac&n=2",
    "RelayBClosed": "event=relay_closed&mac=$mac&n=2",
    "RelayCTriggered": "event=relay_triggered&mac=$mac&n=3",
    "RelayCClosed": "event=relay_closed&mac=$mac&n=3",
    "RelayDTriggered": "event=relay_triggered&mac=$mac&n=4",
    "RelayDClosed": "event=relay_closed&mac=$mac&n=4",
    "InputATriggered": "event=input_triggered&mac=$mac&n=1",
    "InputAClosed": "event=input_closed&mac=$mac&n=1",
    "InputBTriggered": "event=input_triggered&mac=$mac&n=2",
    "InputBClosed": "event=input_closed&mac=$mac&n=2",
    "InputCTriggered": "event=input_triggered&mac=$mac&n=3",
    "InputCClosed": "event=input_closed&mac=$mac&n=3",
    "InputDTriggered": "event=input_triggered&mac=$mac&n=4",
    "InputDClosed": "event=input_closed&mac=$mac&n=4",
}


def test_turzis_queries_are_the_ones_its_controller_writes(
    mock_device_config_factory: Any,
) -> None:
    from custom_components.local_akuvox.coordinator import _turzi_query

    names = {n for n in ACTIONURL_KEYS if n.startswith(("Relay", "Input"))}
    assert names == set(CONTROLLER_QUERIES)
    for name, query in CONTROLLER_QUERIES.items():
        assert _turzi_query(name) == query, name
        url = f"http://10.0.1.40:8090/akuvox/event?{query}"
        assert held_by_turzi(mock_device_config_factory(**{ACTIONURL_KEYS[name]: url}))
