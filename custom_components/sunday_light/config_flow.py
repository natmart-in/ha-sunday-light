"""Config flow for the Sunday Light integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .auth import SundayAuthError, SundayInvalidAuth, login
from .const import (
    CONF_HOMES,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .models import SundayHome
from .polling import homes_option

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {vol.Required(CONF_EMAIL): str, vol.Required(CONF_PASSWORD): str}
)
STEP_REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})


class SundayLightConfigFlow(ConfigFlow, domain=DOMAIN):
    """Sign in with a Sunday account (same credentials as the app)."""

    VERSION = 1

    async def _async_try_login(self, email: str, password: str) -> dict[str, str]:
        return await self.hass.async_add_executor_job(login, email, password)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip().lower()
            try:
                tokens = await self._async_try_login(
                    email, user_input[CONF_PASSWORD]
                )
            except SundayInvalidAuth:
                errors["base"] = "invalid_auth"
            except SundayAuthError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during sign-in")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(email)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=email,
                    data={
                        CONF_EMAIL: email,
                        CONF_REFRESH_TOKEN: tokens["refresh_token"],
                    },
                )
        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        email = reauth_entry.data[CONF_EMAIL]
        if user_input is not None:
            try:
                tokens = await self._async_try_login(
                    email, user_input[CONF_PASSWORD]
                )
            except SundayInvalidAuth:
                errors["base"] = "invalid_auth"
            except SundayAuthError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during re-auth")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates={CONF_REFRESH_TOKEN: tokens["refresh_token"]},
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"email": email},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SundayOptionsFlow:
        return SundayOptionsFlow()


def _home_choices(homes: dict[str, SundayHome]) -> list[SelectOptionDict]:
    """One tick-box per home, by name; same-named homes also show their id."""
    names = [home.name for home in homes.values()]
    return [
        SelectOptionDict(
            value=home.home_id,
            label=(
                home.name
                if names.count(home.name) == 1
                else f"{home.name} ({home.home_id})"
            ),
        )
        for home in sorted(homes.values(), key=lambda home: home.name.lower())
    ]


class SundayOptionsFlow(OptionsFlow):
    """Options: which homes to use, and the polling interval."""

    # The account's homes as they were when the form was first shown. The
    # submit is read against this same list, so a reload or an inventory
    # refresh while the form is open cannot change what a tick means.
    _homes: dict[str, SundayHome] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        if self._homes is None:
            coordinator = getattr(entry, "runtime_data", None)
            self._homes = dict(coordinator.all_homes) if coordinator else {}
        homes = self._homes
        saved_homes: list[str] | None = entry.options.get(CONF_HOMES)
        # Nothing to pick with one home, unless a saved choice needs undoing.
        show_homes = len(homes) > 1 or (bool(homes) and saved_homes is not None)

        errors: dict[str, str] = {}
        if user_input is not None:
            options: dict[str, Any] = {
                CONF_SCAN_INTERVAL: user_input[CONF_SCAN_INTERVAL]
            }
            if show_homes:
                value = homes_option(user_input.get(CONF_HOMES) or [], homes)
                if value is None:
                    pass  # every home: save no choice
                elif value:
                    options[CONF_HOMES] = value
                else:
                    # Never save an empty choice: it would load nothing.
                    errors[CONF_HOMES] = "no_homes"
            elif saved_homes is not None:
                # No picker was shown (the homes could not be listed): keep
                # the saved choice.
                options[CONF_HOMES] = saved_homes
            if not errors:
                return self.async_create_entry(data=options)

        current_interval = (user_input or {}).get(
            CONF_SCAN_INTERVAL,
            entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        fields: dict[Any, Any] = {}
        if show_homes:
            if user_input is not None:
                current_homes = user_input.get(CONF_HOMES) or []
            elif saved_homes is None:
                current_homes = list(homes)
            else:
                current_homes = [hid for hid in saved_homes if hid in homes]
            fields[vol.Required(CONF_HOMES, default=current_homes)] = SelectSelector(
                SelectSelectorConfig(
                    options=_home_choices(homes),
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            )
        fields[vol.Required(CONF_SCAN_INTERVAL, default=current_interval)] = vol.All(
            vol.Coerce(int),
            vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
        )
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(fields), errors=errors
        )
