"""Configure the private, local summary connection."""

import probatio as vol
from aiohttp import ClientError
from homeassistant.config_entries import ConfigFlow
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import read
from .metrics import DOMAIN


class GarminArchiveFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_hassio(self, discovery_info):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        self._settings = {key: discovery_info.config[key] for key in ("host", "token")}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        if user_input is not None:
            return await self.async_step_user(self._settings)
        return self.async_show_form(step_id="confirm", data_schema=vol.Schema({}))

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input:
            try:
                await read(self.hass, user_input, "current")
            except ClientError, TimeoutError, ValueError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Garmin Archiv", data=user_input)
        return self.async_show_form(
            step_id="user",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("host", default="local-garmin-archive"): str,
                    vol.Required("token"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
        )
