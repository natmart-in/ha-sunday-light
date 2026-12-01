"""Sunday Light — Home Assistant integration for the Sunday SL1 lamp."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SundayApiClient
from .auth import SundayAuth
from .const import CONF_HOMES, CONF_REFRESH_TOKEN, DOMAIN
from .coordinator import SundayCoordinator

PLATFORMS: list[Platform] = [Platform.LIGHT]

type SundayConfigEntry = ConfigEntry[SundayCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: SundayConfigEntry) -> bool:
    session = async_get_clientsession(hass)

    def _save_refresh_token(new_token: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REFRESH_TOKEN: new_token}
        )

    auth = SundayAuth(
        session,
        entry.data[CONF_REFRESH_TOKEN],
        on_refresh_token_update=_save_refresh_token,
    )
    coordinator = SundayCoordinator(hass, entry, SundayApiClient(session, auth))
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: SundayConfigEntry
) -> None:
    _async_remove_unpicked_devices(hass, entry)
    await hass.config_entries.async_reload(entry.entry_id)


def _device_lamp_ids(device: dr.DeviceEntry) -> set[str]:
    return {ident for domain, ident in device.identifiers if domain == DOMAIN}


@callback
def _async_remove_unpicked_devices(
    hass: HomeAssistant, entry: SundayConfigEntry
) -> None:
    """Remove the lights of homes just taken out in the options.

    Runs before the reload, while the coordinator still holds the homes that
    were in use, so it removes exactly those lights and nothing else.
    """
    picked = entry.options.get(CONF_HOMES)
    coordinator = getattr(entry, "runtime_data", None)
    if not picked or coordinator is None or coordinator.data is None:
        return
    unpicked = {
        lamp_id
        for lamp_id, info in coordinator.data.lamps.items()
        if info.home_id not in picked
    }
    if not unpicked:
        return
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if _device_lamp_ids(device) & unpicked:
            registry.async_update_device(
                device.id, remove_config_entry_id=entry.entry_id
            )


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: SundayConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let a light be deleted by hand once the integration no longer has it."""
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None or coordinator.data is None:
        return False
    return not _device_lamp_ids(device) & set(coordinator.data.lamps)


async def async_unload_entry(hass: HomeAssistant, entry: SundayConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
