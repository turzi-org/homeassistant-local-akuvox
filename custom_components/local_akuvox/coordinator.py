# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""DataUpdateCoordinator for the Akuvox integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from pylocal_akuvox import (
    AkuvoxAuthenticationError,
    AkuvoxConnectionError,
    AkuvoxDevice,
    AkuvoxDeviceError,
    AkuvoxError,
    AkuvoxParseError,
    AkuvoxUnsupportedError,
    DeviceInfo,
    User,
)

from .const import (
    ACTIONURL_KEYS,
    CONFIG_KEY_LOCATION,
    CONFIG_KEY_RELAY_HOLD_DELAY,
    CONFIG_KEY_RELAY_MODE_SUFFIX,
    CONFIG_KEY_RELAY_NAME,
    CONFIG_KEY_RELAY_PREFIX,
    CONFIG_KEY_RELAY_TYPE_SUFFIX,
    DEFAULT_HOLD_DELAY_SECONDS,
    DEFAULT_RELAY_MODE,
    DEFAULT_RELAY_TYPE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    RELAY_KEY_RE,
    input_trigger_config_keys,
)
from .device import async_get_input_status

_LOGGER = logging.getLogger(__name__)

_USER_CACHE_TTL_SECONDS = 300  # 5 minutes

# The device config is large (about 125 KB on an S535) and some units have
# hung around config downloads, so it is cached for a long time. It still
# has to be re-read now and then: the input trigger levels live in it and
# are edited on the device itself, where nothing tells us.
_CONFIG_CACHE_TTL_SECONDS = 3600  # 1 hour

# The Action URL keys of the relays and inputs: whoever holds them is told
# each relay and input change by the panel itself.
_RELAY_INPUT_URL_KEYS = {
    key: name for name, key in ACTIONURL_KEYS.items() if name.startswith(("Relay", "Input"))
}


def _turzi_query(name: str) -> str:
    """Return the query Turzi's controller writes on a relay or input key.

    The controller's own (``drivers/akuvox.py`` ``_QUERY_TEMPLATES`` in
    turzi-apps): ``RelayATriggered`` calls
    ``...?event=relay_triggered&mac=$mac&n=1``, at whatever address the
    controller has. The query, not the host, is what is Turzi's.

    Args:
        name: The key's logical name, such as ``RelayATriggered``.

    Returns:
        The query string, as stored on the panel.

    """
    kind, letter, state = name[:5].lower(), name[5], name[6:].lower()
    return f"event={kind}_{state}&mac=$mac&n={ord(letter) - 64}"


def held_by_turzi(device_config: Any) -> bool:
    """Whether Turzi Access holds the panel's relay and input callbacks.

    Turzi Access (turzi-apps#3810) takes a panel's relay and input Action
    URLs and gives Home Assistant their state from the building's broker.
    It is recognised by its own URL, the same way its controller tells
    its URLs from someone else's: a URL of anyone else (this
    integration's webhook, Node-RED, an installer's server) is not a
    hold, so nothing stops polling for it.

    Args:
        device_config: The panel's config.

    Returns:
        True if a relay or input key carries Turzi's URL.

    """
    for key, name in _RELAY_INPUT_URL_KEYS.items():
        url = str(device_config.get(key, "") or "").strip()
        query = _turzi_query(name)
        if url.endswith(("?" + query, "&" + query)):
            return True
    return False


@dataclass(frozen=True)
class RelayConfig:
    """Per-relay configuration extracted from device config.

    Attributes:
        name: Display name from config (empty triggers fallback).
        hold_delay: Unlock duration in seconds.
        relay_type: 0=NO (normally-open), 1=NC (normally-closed).
        relay_mode: 0=Auto-close, 1=Manual.

    """

    name: str = ""
    hold_delay: int = DEFAULT_HOLD_DELAY_SECONDS
    relay_type: int = DEFAULT_RELAY_TYPE
    relay_mode: int = DEFAULT_RELAY_MODE


def _parse_config_int(
    value: str | None,
    *,
    default: int,
    min_val: int | None = None,
    max_val: int | None = None,
    allowed: set[int] | None = None,
    key: str = "",
) -> int:
    """Parse a string config value to an integer with validation.

    Args:
        value: The string value to parse (None returns default).
        default: Default to return on parse/validation failure.
        min_val: Minimum acceptable value (inclusive).
        max_val: Maximum acceptable value (inclusive).
        allowed: Set of explicitly allowed values.
        key: Config key name for log messages.

    Returns:
        Parsed integer or default on failure.

    """
    if value is None:
        return default
    try:
        result = int(value)
    except (ValueError, TypeError):
        if value != "":
            _LOGGER.warning(
                "Invalid integer value '%s' for config key '%s', using default %d",
                value,
                key,
                default,
            )
        return default

    if min_val is not None and result < min_val:
        _LOGGER.warning(
            "Value %d for '%s' below minimum %d, using default %d",
            result,
            key,
            min_val,
            default,
        )
        return default

    if max_val is not None and result > max_val:
        _LOGGER.warning(
            "Value %d for '%s' above maximum %d, using default %d",
            result,
            key,
            max_val,
            default,
        )
        return default

    if allowed is not None and result not in allowed:
        _LOGGER.warning(
            "Value %d for '%s' not in allowed set %s, using default %d",
            result,
            key,
            allowed,
            default,
        )
        return default

    return result


def _build_relay_config(config: Any, letter: str) -> RelayConfig:
    """Build a RelayConfig from a DeviceConfig for a given relay letter.

    Args:
        config: DeviceConfig instance with dict-like access.
        letter: Relay letter suffix (e.g., "A", "B").

    Returns:
        RelayConfig with parsed values or defaults for missing keys.

    """
    name = config.get(f"{CONFIG_KEY_RELAY_NAME}{letter}", "")
    hold_delay = _parse_config_int(
        config.get(
            f"{CONFIG_KEY_RELAY_HOLD_DELAY}{letter}",
            str(DEFAULT_HOLD_DELAY_SECONDS),
        ),
        default=DEFAULT_HOLD_DELAY_SECONDS,
        min_val=1,
        key=f"HoldDelay{letter}",
    )
    relay_type = _parse_config_int(
        config.get(
            f"{CONFIG_KEY_RELAY_PREFIX}{letter}{CONFIG_KEY_RELAY_TYPE_SUFFIX}",
            str(DEFAULT_RELAY_TYPE),
        ),
        default=DEFAULT_RELAY_TYPE,
        allowed={0, 1},
        key=f"Relay{letter}Type",
    )
    relay_mode = _parse_config_int(
        config.get(
            f"{CONFIG_KEY_RELAY_PREFIX}{letter}{CONFIG_KEY_RELAY_MODE_SUFFIX}",
            str(DEFAULT_RELAY_MODE),
        ),
        default=DEFAULT_RELAY_MODE,
        allowed={0, 1},
        key=f"Relay{letter}Mode",
    )
    return RelayConfig(
        name=name,
        hold_delay=hold_delay,
        relay_type=relay_type,
        relay_mode=relay_mode,
    )


def _build_input_triggers(config: Any) -> dict[str, int]:
    """Read each input's trigger level from a DeviceConfig.

    Args:
        config: DeviceConfig instance with dict-like access.

    Returns:
        Input letter to the level (0 or 1) that counts as triggered.
        Inputs whose key is missing or unparseable are left out.

    """
    triggers: dict[str, int] = {}
    for letter in "ABCD":
        for key in input_trigger_config_keys(letter):
            value = config.get(key, None)
            if value is None or value == "":
                continue
            level = _parse_config_int(
                value,
                default=-1,
                allowed={0, 1},
                key=key,
            )
            if level in (0, 1):
                triggers[letter] = level
                break
    return triggers


@dataclass
class AkuvoxCoordinatorData:
    """Data class for coordinator update results."""

    device_info: DeviceInfo
    relay_status: dict[str, Any]
    device_name: str = ""
    relay_configs: dict[str, RelayConfig] = field(default_factory=dict)
    users: list[User] = field(default_factory=list)
    # Input letter -> current level (0 = low, 1 = high); empty when the
    # device cannot report it.
    input_status: dict[str, int] = field(default_factory=dict)
    # Input letter -> level that counts as "triggered", from device config.
    input_triggers: dict[str, int] = field(default_factory=dict)


class AkuvoxDataUpdateCoordinator(
    DataUpdateCoordinator[AkuvoxCoordinatorData],
):
    """Coordinator to manage Akuvox device data updates."""

    def __init__(
        self,
        hass: HomeAssistant,
        device: AkuvoxDevice,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: The Home Assistant instance.
            device: The AkuvoxDevice instance for API calls.

        """
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.device = device
        self._cached_device_info: DeviceInfo | None = None
        self._cached_device_name: str | None = None
        self._cached_relay_configs: dict[str, RelayConfig] | None = None
        self._cached_users: list[User] = []
        self._cached_input_triggers: dict[str, int] = {}
        self._last_user_fetch: float | None = None
        self._was_unavailable: bool = False
        self._config_refresh_requested: bool = False
        self._last_config_fetch: float | None = None
        self.relay_settings: dict[str, dict[str, Any]] = {}
        # Turzi Access holds the relay and input callbacks (#3810): their
        # state comes from it, so they are not polled here.
        self.turzi_held: bool = False
        self._cached_relay_keys: list[str] | None = None

    def get_user_by_pin(self, pin: str) -> User | None:
        """Look up a user by their private PIN from the cache.

        Args:
            pin: The PIN code to match against cached users.

        Returns:
            The matching User, or None if not found.

        """
        for user in self._cached_users:
            if user.private_pin == pin:
                return user
        return None

    def update_user_cache(self, users: list[User]) -> None:
        """Replace the cached user list.

        Args:
            users: Fresh user list from the device.

        """
        self._cached_users = list(users)
        self._last_user_fetch = monotonic()

    def _should_fetch_config(self) -> bool:
        """Determine whether device config should be fetched.

        Returns:
            True if config has never been fetched, a refresh was
            requested, the device recovered from unavailable state, or
            the cached copy is older than the cache TTL.

        """
        if self._cached_device_name is None or self._config_refresh_requested:
            return True
        if self._was_unavailable:
            return True
        return (
            self._last_config_fetch is None
            or monotonic() - self._last_config_fetch >= _CONFIG_CACHE_TTL_SECONDS
        )

    def request_config_refresh(self) -> None:
        """Re-read the device config on the next update.

        Call after writing settings to the device, so cached values
        derived from its config (relay names, hold delays) follow.
        """
        self._config_refresh_requested = True

    def _fetch_config_from_device_config(
        self,
        device_config: Any,
        relay_status: dict[str, Any],
    ) -> None:
        """Parse device config and update cached values.

        Args:
            device_config: DeviceConfig from the device.
            relay_status: Current relay status dict for
                discovering relay letters.

        """
        self._cached_device_name = device_config.get(
            CONFIG_KEY_LOCATION,
            "",
        )
        relay_configs: dict[str, RelayConfig] = {}
        for key in relay_status:
            match = RELAY_KEY_RE.fullmatch(key)
            if match:
                letter = match.group(1)
                relay_configs[letter] = _build_relay_config(
                    device_config,
                    letter,
                )
        self._cached_relay_configs = relay_configs
        self._cached_input_triggers = _build_input_triggers(device_config)
        self._set_turzi_held(held_by_turzi(device_config))

    def _set_turzi_held(self, held: bool) -> None:
        """Stop or resume polling relays and inputs, and say why.

        While held, the coordinator wakes only to re-read the config, as
        often as it would anyway, so a panel given back is polled again.
        A Repairs note says where the state comes from now.
        """
        if held == self.turzi_held:
            return
        self.turzi_held = held
        self.update_interval = timedelta(
            seconds=_CONFIG_CACHE_TTL_SECONDS if held else DEFAULT_SCAN_INTERVAL,
        )
        mac = (
            self._cached_device_info.mac_address.lower().replace(":", "")
            if self._cached_device_info is not None
            else ""
        )
        issue_id = f"turzi_access_holds_{mac}"
        name = self._cached_device_name or mac
        if held:
            _LOGGER.info(
                "%s: Turzi Access holds the relay and input callbacks; "
                "no longer polling them",
                name,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="turzi_access_holds",
                translation_placeholders={"name": name},
            )
        else:
            _LOGGER.info("%s: relay and input callbacks are back; polling", name)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _apply_default_config(
        self,
        relay_status: dict[str, Any],
        model: str,
    ) -> None:
        """Apply default config values when fetch fails.

        Only overwrites cached values if none exist yet.

        Args:
            relay_status: Current relay status dict.
            model: Device model for fallback name.

        """
        if self._cached_device_name is None:
            self._cached_device_name = f"Akuvox {model}"
        if self._cached_relay_configs is None:
            relay_configs: dict[str, RelayConfig] = {}
            for key in relay_status:
                match = RELAY_KEY_RE.fullmatch(key)
                if match:
                    letter = match.group(1)
                    relay_configs[letter] = RelayConfig()
            self._cached_relay_configs = relay_configs

    async def _async_fetch_device_config(
        self,
        relay_status: dict[str, Any],
    ) -> None:
        """Fetch and parse device config if needed.

        Args:
            relay_status: Current relay status for letter discovery.

        Raises:
            ConfigEntryAuthFailed: On authentication errors.

        """
        if not self._should_fetch_config():
            return

        get_device_config = getattr(self.device, "get_device_config", None)
        if not callable(get_device_config):
            _LOGGER.warning(
                "Device does not support get_device_config; using %s values",
                "cached" if self._cached_device_name is not None else "default",
            )
            self._apply_default_config(
                relay_status,
                self._cached_device_info.model
                if self._cached_device_info is not None
                else "Unknown",
            )
            self._was_unavailable = False
            self._config_refresh_requested = False
            self._last_config_fetch = monotonic()
            return

        try:
            device_config = await get_device_config()
            self._fetch_config_from_device_config(
                device_config,
                relay_status,
            )
        except AkuvoxAuthenticationError as err:
            raise ConfigEntryAuthFailed(
                f"Authentication failed during config fetch: {err}",
            ) from err
        except (
            AkuvoxConnectionError,
            AkuvoxDeviceError,
            AkuvoxParseError,
        ) as err:
            _LOGGER.warning(
                "Failed to fetch device config (%s), using %s values",
                err,
                "cached" if self._cached_device_name is not None else "default",
            )
            self._apply_default_config(
                relay_status,
                self._cached_device_info.model
                if self._cached_device_info is not None
                else "Unknown",
            )
        self._was_unavailable = False
        self._config_refresh_requested = False
        self._last_config_fetch = monotonic()

    async def _async_fetch_users(self) -> None:
        """Fetch and cache user list from the device.

        Skips the fetch if the cache was populated within the TTL
        window.  Non-fatal: logs a warning on failure and keeps the
        previous cache intact.

        """
        if (
            self._last_user_fetch is not None
            and monotonic() - self._last_user_fetch < _USER_CACHE_TTL_SECONDS
        ):
            return

        list_users = getattr(self.device, "list_users", None)
        if not callable(list_users):
            return

        try:
            users = await list_users(page=None)
            self._cached_users = users if users is not None else []
            self._last_user_fetch = monotonic()
        except AkuvoxError as err:
            _LOGGER.warning(
                "Failed to fetch users from Akuvox device; keeping cache: %s",
                err,
            )
        except Exception:
            _LOGGER.exception(
                "Unexpected error while fetching users; keeping cache",
            )

    async def _async_fetch_input_status(self) -> dict[str, int]:
        """Read input levels from the device.

        Non-fatal: the relay call that precedes this already established
        that the device is reachable, and some models have no input
        status endpoint, so any failure here yields an empty result and
        the input sensors keep what webhooks last told them.

        Returns:
            Input letter to level, or an empty dict on failure.

        """
        try:
            return await async_get_input_status(self.device)
        except AkuvoxError as err:
            _LOGGER.debug("Could not read input status: %s", err)
        except Exception:
            _LOGGER.exception("Unexpected error reading input status")
        return {}

    async def _async_update_data(self) -> AkuvoxCoordinatorData:
        """Fetch data from the Akuvox device.

        Returns:
            AkuvoxCoordinatorData with device info, relay status,
            device name, and relay configs.

        Raises:
            UpdateFailed: On connection, device, or parse errors.
            ConfigEntryAuthFailed: On authentication errors.

        """
        if self.turzi_held and self._cached_relay_keys is not None:
            # Held by Turzi Access: no relay poll. The keys stay, so the
            # entities stay; their state is unknown here, never guessed.
            self._config_refresh_requested = True
            return await self._async_update_held(
                dict.fromkeys(self._cached_relay_keys),
            )
        relay_status = await self._async_fetch_relay_status()
        self._cached_relay_keys = list(relay_status)

        if self._cached_device_info is None:
            try:
                self._cached_device_info = await self.device.get_info()
            except AkuvoxAuthenticationError as err:
                raise ConfigEntryAuthFailed(
                    f"Authentication failed: {err}",
                ) from err
            except (
                AkuvoxConnectionError,
                AkuvoxDeviceError,
                AkuvoxParseError,
                AkuvoxUnsupportedError,
            ) as err:
                raise UpdateFailed(
                    f"Failed to get device info: {err}",
                ) from err

        await self._async_fetch_device_config(relay_status)
        if self.turzi_held:
            return await self._async_update_held(
                dict.fromkeys(relay_status),
                fetched=True,
            )

        await self._async_fetch_users()

        input_status = await self._async_fetch_input_status()

        return AkuvoxCoordinatorData(
            device_info=self._cached_device_info,
            relay_status=relay_status,
            device_name=self._cached_device_name or "",
            relay_configs=self._cached_relay_configs or {},
            users=list(self._cached_users),
            input_status=input_status,
            input_triggers=dict(self._cached_input_triggers),
        )

    async def _async_update_held(
        self,
        relay_status: dict[str, Any],
        *,
        fetched: bool = False,
    ) -> AkuvoxCoordinatorData:
        """One update of a panel whose relays and inputs Turzi Access holds.

        Everything else goes on: its config (which also says when it is
        given back), its users. Relay and input state is not read.

        Args:
            relay_status: The relay keys, each with no state.
            fetched: The config was already read in this update.

        Returns:
            AkuvoxCoordinatorData with no relay or input state.

        """
        if not fetched:
            await self._async_fetch_device_config(relay_status)
        await self._async_fetch_users()
        if not self.turzi_held:
            # Given back during this update: the next one polls as before.
            self.update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
        if self._cached_device_info is None:
            raise UpdateFailed("No device info yet")
        return AkuvoxCoordinatorData(
            device_info=self._cached_device_info,
            relay_status=relay_status,
            device_name=self._cached_device_name or "",
            relay_configs=self._cached_relay_configs or {},
            users=list(self._cached_users),
            input_status={},
            input_triggers=dict(self._cached_input_triggers),
        )

    async def _async_fetch_relay_status(self) -> dict[str, Any]:
        """Read the relays' state, which also says the device answers.

        Returns:
            The relay status dict.

        Raises:
            UpdateFailed: On connection, device, or parse errors.
            ConfigEntryAuthFailed: On authentication errors.

        """
        try:
            return await self.device.get_relay_status()
        except AkuvoxAuthenticationError as err:
            self._was_unavailable = True
            raise ConfigEntryAuthFailed(
                f"Authentication failed: {err}",
            ) from err
        except AkuvoxConnectionError as err:
            self._was_unavailable = True
            raise UpdateFailed(
                f"Connection error: {err}",
            ) from err
        except AkuvoxDeviceError as err:
            self._was_unavailable = True
            raise UpdateFailed(
                f"Device error: {err}",
            ) from err
        except AkuvoxParseError as err:
            self._was_unavailable = True
            raise UpdateFailed(
                f"Parse error: {err}",
            ) from err
        except AkuvoxUnsupportedError as err:
            self._was_unavailable = True
            raise UpdateFailed(
                f"Unsupported by device: {err}",
            ) from err
