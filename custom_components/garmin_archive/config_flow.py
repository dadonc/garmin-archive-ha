"""Configure the private, local summary connection."""

import probatio as vol
from aiohttp import ClientError
from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    SelectSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import read
from .metrics import DOMAIN, METRICS


class GarminArchiveFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return PublicationOptions()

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


class PublicationOptions(OptionsFlow):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        opts = self.config_entry.options
        profiles = {
            "personal": "Persönlich",
            "household": "Haushalt",
            "minimal": "Minimal",
            "archive": "Nur Archiv",
        }
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "profile", default=opts.get("profile", "personal")
                    ): SelectSelector(
                        {
                            "options": [
                                {"value": key, "label": name}
                                for key, name in profiles.items()
                            ]
                        }
                    ),
                    vol.Optional(
                        "exclude", default=opts.get("exclude", [])
                    ): SelectSelector(
                        {
                            "options": [
                                {"value": key, "label": info[0]}
                                for key, info in sorted(
                                    METRICS.items(),
                                    key=lambda item: item[1][0].casefold(),
                                )
                            ],
                            "multiple": True,
                        }
                    ),
                    vol.Optional(
                        "watch_hours", default=opts.get("watch_hours", "12")
                    ): SelectSelector(
                        {
                            "options": [
                                {
                                    "value": str(n),
                                    "label": f"{n}h"
                                    if n
                                    else "Aus · alle Sync-Hinweise deaktiviert",
                                }
                                for n in (0, 6, 12, 24, 48)
                            ]
                        }
                    ),
                    vol.Required(
                        "environment", default=opts.get("environment", True)
                    ): bool,
                    vol.Optional(
                        "bedroom", default=opts.get("bedroom", [])
                    ): EntitySelector(
                        {"multiple": True, "filter": {"domain": ["light", "sensor"]}}
                    ),
                }
            ),
        )
