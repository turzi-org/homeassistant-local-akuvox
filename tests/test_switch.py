# SPDX-FileCopyrightText: 2026 Turzi
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Akuvox autolatch (relocking) switch entity."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)

from custom_components.local_akuvox.const import DOMAIN
from tests.conftest import MOCK_MAC

AUTOLATCH_ENTITY = "switch.testlab_autolatch"
AUTOLATCH_UNIQUE_ID = f"{MOCK_MAC.lower().replace(':', '')}_autolatch_a"


@pytest.mark.parametrize(
    ("restored", "expected"),
    [
        ("on", True),
        ("off", False),
        # The panel was offline when Home Assistant stopped (Turzi #3921).
        ("unavailable", True),
        ("unknown", True),
        (None, True),
    ],
)
async def test_autolatch_restore(
    hass: HomeAssistant,
    mock_akuvox_device: AsyncMock,
    mock_config_entry_data_none: dict[str, Any],
    restored: str | None,
    expected: bool,
) -> None:
    """Only a saved "off" turns relocking off."""
    er.async_get(hass).async_get_or_create(
        "switch",
        DOMAIN,
        AUTOLATCH_UNIQUE_ID,
        suggested_object_id=AUTOLATCH_ENTITY.split(".")[1],
    )
    if restored is not None:
        mock_restore_cache(hass, [State(AUTOLATCH_ENTITY, restored)])

    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_config_entry_data_none, unique_id=MOCK_MAC
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(AUTOLATCH_ENTITY)
    assert state is not None
    assert state.state == ("on" if expected else "off")
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.relay_settings["A"]["autolatch"] is expected
