"""Polling coordinator for Sunday lamps."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import SundayApiClient, SundayApiError
from .auth import SundayAuthError, SundayInvalidAuth
from .const import (
    CONF_HOMES,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    INVENTORY_MAX_AGE,
)
from .models import LampState, SundayHome, SundayLampInfo, SundayRoom
from .polling import poll_targets, select_homes

_LOGGER = logging.getLogger(__name__)


@dataclass
class SundayData:
    """Snapshot of inventory plus live lamp states."""

    homes: dict[str, SundayHome] = field(default_factory=dict)
    rooms: dict[str, SundayRoom] = field(default_factory=dict)
    lamps: dict[str, SundayLampInfo] = field(default_factory=dict)
    states: dict[str, LampState] = field(default_factory=dict)


class SundayCoordinator(DataUpdateCoordinator[SundayData]):
    """Polls lamp state per room (one bulk request per room per tick).

    Only the homes picked in the options are used, and only rooms with at
    least one light that is not disabled are polled.
    """

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, api: SundayApiClient
    ) -> None:
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.api = api
        # Every home on the account, for the options form.
        self.all_homes: dict[str, SundayHome] = {}
        # What the last tick read.
        self.polled_rooms: list[str] = []
        self.polled_lamps: list[str] = []
        self._selected_homes: list[str] | None = entry.options.get(CONF_HOMES)
        self._homes: dict[str, SundayHome] = {}
        self._rooms: dict[str, SundayRoom] = {}
        self._lamps: dict[str, SundayLampInfo] = {}
        self._inventory_ts = 0.0
        self._inventory_stale = False
        self._missing: set[str] = set()

    async def _async_setup(self) -> None:
        await self._async_refresh_inventory()

    async def _async_refresh_inventory(self) -> None:
        self._inventory_stale = False
        try:
            all_homes = await self.api.async_get_homes()
            homes = select_homes(all_homes, self._selected_homes)
            rooms: dict[str, SundayRoom] = {}
            lamps: dict[str, SundayLampInfo] = {}
            for home in homes:
                for room in await self.api.async_get_rooms(home.home_id):
                    rooms[room.room_id] = room
                for lamp in await self.api.async_get_home_lamps(home.home_id):
                    lamps[lamp.lamp_id] = lamp
        except SundayInvalidAuth:
            raise
        except (SundayApiError, SundayAuthError):
            if not self._lamps:
                raise
            _LOGGER.warning(
                "Inventory refresh failed; keeping cached inventory", exc_info=True
            )
            return
        if all_homes and not homes:
            _LOGGER.warning(
                "None of the homes picked in the options are on this account"
            )
        self.all_homes = {home.home_id: home for home in all_homes}
        self._homes = {home.home_id: home for home in homes}
        self._rooms = rooms
        self._lamps = lamps
        self._inventory_ts = time.monotonic()

    def _lamp_disabled(self, lamp_id: str) -> bool:
        """True when the lamp's light entity is disabled in Home Assistant
        (on its own or through its device). A lamp not yet in the registry
        is new and counts as enabled."""
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(Platform.LIGHT, DOMAIN, lamp_id)
        if entity_id is None:
            return False
        entity = registry.async_get(entity_id)
        return entity is not None and entity.disabled

    def _note_missing_lamps(self, rooms_read: set[str], lamps_read: set[str]) -> None:
        """A light its room's reply left out has probably been moved to another
        room in the Sunday app. Refresh the inventory on the next tick instead
        of waiting out INVENTORY_MAX_AGE, so its new room is read. Once per
        set of missing lights, so a lasting mismatch cannot refresh on every
        tick."""
        missing = {
            lamp_id
            for lamp_id, info in self._lamps.items()
            if info.room_id in rooms_read
            and lamp_id not in lamps_read
            and not self._lamp_disabled(lamp_id)
        }
        if missing and missing != self._missing:
            self._inventory_stale = True
        self._missing = missing

    async def _async_update_data(self) -> SundayData:
        try:
            if (
                self._inventory_stale
                or time.monotonic() - self._inventory_ts > INVENTORY_MAX_AGE
            ):
                await self._async_refresh_inventory()

            room_ids, roomless = poll_targets(
                self._lamps.values(), self._lamp_disabled
            )
            self.polled_rooms, self.polled_lamps = room_ids, roomless
            tasks = [self.api.async_get_room_state(rid) for rid in room_ids]
            tasks += [self.api.async_get_lamp_state(lid) for lid in roomless]

            states: dict[str, LampState] = dict(self.data.states) if self.data else {}
            results = await asyncio.gather(*tasks, return_exceptions=True)
            successes = 0
            last_error: BaseException | None = None
            rooms_read: set[str] = set()
            lamps_read: set[str] = set()
            for target, result in zip(room_ids + roomless, results):
                if isinstance(result, BaseException):
                    if isinstance(result, SundayInvalidAuth):
                        raise result
                    last_error = result
                    continue
                successes += 1
                if isinstance(result, list):
                    rooms_read.add(target)
                items = result if isinstance(result, list) else [result]
                for state in items:
                    if state is not None:
                        states[state.lamp_id] = state
                        lamps_read.add(state.lamp_id)
            if tasks and successes == 0:
                raise UpdateFailed(f"All state requests failed: {last_error}")
            self._note_missing_lamps(rooms_read, lamps_read)

            return SundayData(
                homes=dict(self._homes),
                rooms=dict(self._rooms),
                lamps=dict(self._lamps),
                states=states,
            )
        except SundayInvalidAuth as err:
            raise ConfigEntryAuthFailed from err
        except (SundayApiError, SundayAuthError) as err:
            raise UpdateFailed(str(err)) from err
