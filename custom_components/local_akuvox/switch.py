# SPDX-License-Identifier: Apache-2.0
"""Switch platform for Akuvox relays."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import (
    SwitchDeviceClass,
    SwitchEntity,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, RELAY_KEY_RE
from .coordinator import AkuvoxDataUpdateCoordinator, RelayConfig
from .device import async_trigger_relay
from .entity import AkuvoxEntity

_LOGGER = logging.getLogger(__name__)


def _relay_is_on(status: Any) -> bool:
    """Interpret a relay status value as reported by the device.

    Devices report ``0``/``1`` (also as digit strings); older firmware
    and the lock platform's tests use ``closed``/``open`` and
    ``inactive``/``active``.

    Args:
        status: Raw relay status value.

    Returns:
        True when the relay is triggered (open/active).

    """
    if isinstance(status, str):
        normalized = status.strip().lower()
        if normalized in ("open", "active"):
            return True
        if normalized in ("closed", "inactive"):
            return False
        try:
            return int(normalized) == 1
        except ValueError:
            return False
    try:
        return int(status) == 1
    except (TypeError, ValueError):
        return False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Akuvox switch entities from a config entry."""
    coordinator: AkuvoxDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    from .const import CONF_ENTITY_CONFIG

    effective = {**entry.data, **entry.options}
    entity_config = effective.get(CONF_ENTITY_CONFIG, {})

    entities: list[AkuvoxRelaySwitch] = []
    if coordinator.data and coordinator.data.relay_status:
        for key in sorted(coordinator.data.relay_status):
            match = RELAY_KEY_RE.fullmatch(key)
            if match:
                letter = match.group(1)
                relay_config = coordinator.data.relay_configs.get(
                    letter, RelayConfig()
                )
                relay_opts = entity_config.get(f"relay_{letter.lower()}", {})
                entities.append(
                    AkuvoxRelaySwitch(
                        coordinator=coordinator,
                        relay_letter=letter,
                        relay_config=relay_config,
                        custom_name=relay_opts.get("name", ""),
                    )
                )
                
                # Add autolatch configuration switch
                entities.append(
                    AkuvoxAutolatchSwitch(
                        coordinator=coordinator,
                        relay_letter=letter,
                    )
                )

    async_add_entities(entities)


class AkuvoxRelaySwitch(AkuvoxEntity, SwitchEntity):
    """Represents an Akuvox relay as a switch entity.

    Unlike the lock entity, the switch provides simple on/off control
    using manual mode (mode=1), suitable for relays controlling gates,
    lights, or other non-lock devices.
    """

    _attr_has_entity_name = True
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: AkuvoxDataUpdateCoordinator,
        relay_letter: str,
        relay_config: RelayConfig,
        custom_name: str = "",
    ) -> None:
        """Initialize the relay switch.

        Args:
            coordinator: The data update coordinator.
            relay_letter: Relay letter (A, B, C, D).
            relay_config: Configuration for this relay.
            custom_name: User-configured custom name (overrides device).
        """
        super().__init__(coordinator)
        self._relay_letter = relay_letter
        self._relay_key = f"Relay{relay_letter}"
        self._relay_config = relay_config

        # Priority: user config name > device config name > default label
        if custom_name.strip():
            self._attr_name = f"{custom_name.strip()} Switch"
        else:
            name = relay_config.name.strip() if relay_config.name else ""
            self._attr_name = f"{name} Switch" if name else f"Relay {relay_letter} Switch"

        mac_clean = (
            coordinator.data.device_info.mac_address.lower().replace(":", "")
        )
        self._attr_unique_id = f"{mac_clean}_switch_{relay_letter.lower()}"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        if self.coordinator.data and self.coordinator.data.relay_status:
            status = self.coordinator.data.relay_status.get(self._relay_key)
            if status is None and self.coordinator.turzi_held:
                # Turzi Access holds this relay (#3810): unknown here, never
                # the last state polled. Still commandable.
                self._attr_is_on = None
            elif status is not None:
                # Status is typically a dict with 'status' key or an int
                if isinstance(status, dict):
                    status = status.get("status", 0)
                self._attr_is_on = _relay_is_on(status)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the relay on (manual mode, stays on)."""
        relay_num = ord(self._relay_letter) - ord("A") + 1
        await async_trigger_relay(
            self.coordinator.device,
            num=relay_num,
            mode=1,  # Manual mode — stays on
            level=self._relay_config.relay_type,
            delay=self._relay_config.hold_delay,
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the relay off (manual mode, toggle back)."""
        relay_num = ord(self._relay_letter) - ord("A") + 1
        await async_trigger_relay(
            self.coordinator.device,
            num=relay_num,
            mode=1,  # Manual mode — toggle
            level=self._relay_config.relay_type,
            delay=self._relay_config.hold_delay,
        )
        await self.coordinator.async_request_refresh()

class AkuvoxAutolatchSwitch(AkuvoxEntity, SwitchEntity, RestoreEntity):
    """Represents a configuration switch for relay autolatch."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: AkuvoxDataUpdateCoordinator,
        relay_letter: str,
    ) -> None:
        """Initialize the autolatch switch entity.

        Args:
            coordinator: The data update coordinator.
            relay_letter: Relay letter (A, B, C, D).
        """
        super().__init__(coordinator)
        self._relay_letter = relay_letter
        
        relay_cfg = coordinator.data.relay_configs.get(relay_letter)
        name = relay_cfg.name.strip() if relay_cfg and relay_cfg.name else ""
        self._attr_name = f"Autolatch ({name})" if name else f"Autolatch (Relay {relay_letter})"
        
        mac_clean = (
            coordinator.data.device_info.mac_address.lower().replace(":", "")
        )
        self._attr_unique_id = f"{mac_clean}_autolatch_{relay_letter.lower()}"
        self._attr_is_on = True
        
        # Initialize default state inside coordinator settings
        if self._relay_letter not in self.coordinator.relay_settings:
            self.coordinator.relay_settings[self._relay_letter] = {}

    async def async_added_to_hass(self) -> None:
        """Handle entity which will be added."""
        await super().async_added_to_hass()
        
        # Restore previous state
        last_state = await self.async_get_last_state()
        # "unavailable" (panel offline at shutdown) must not turn relocking off.
        if last_state and last_state.state in ("on", "off"):
            self._attr_is_on = last_state.state == "on"
            
        # Push to coordinator
        self.coordinator.relay_settings[self._relay_letter]["autolatch"] = self._attr_is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable autolatch."""
        self._attr_is_on = True
        self.coordinator.relay_settings[self._relay_letter]["autolatch"] = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable autolatch."""
        self._attr_is_on = False
        self.coordinator.relay_settings[self._relay_letter]["autolatch"] = False
        self.async_write_ha_state()
