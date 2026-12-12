"""Configure a K01 with per-device credentials or an existing profile."""

import json

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow
from homeassistant.helpers import selector

from . import DOMAIN
from .driver import Profile

SECRET = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)
FIELDS = {
    "address": str,
    "product_id": str,
    "category": str,
    "device_id": SECRET,
    "uuid": SECRET,
    "local_key": SECRET,
    "ble_unlock_check": SECRET,
}


class KnobConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["manual", "profile"])

    async def async_step_manual(self, user_input=None):
        return await self._configure("manual", user_input)

    async def async_step_profile(self, user_input=None):
        return await self._configure("profile", user_input)

    async def _configure(self, step, user_input):
        errors = {}
        if user_input is not None:
            try:
                raw = (
                    json.loads(user_input["profile"])
                    if step == "profile"
                    else user_input
                )
                data = {key: raw[key].strip() for key in FIELDS}
                if raw.get("sec_key"):
                    data["sec_key"] = raw["sec_key"].strip()
                profile = Profile(data)
                if not profile.credentials.ble_unlock_check:
                    raise ValueError
            except (ValueError, KeyError, TypeError, AttributeError):
                errors["base"] = "invalid_profile"
            else:
                await self.async_set_unique_id(profile.address)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input["name"],
                    data={
                        **data,
                        "address": profile.address,
                        "interval": user_input["interval"],
                    },
                )
        fields = FIELDS if step == "manual" else {"profile": SECRET}
        return self.async_show_form(
            step_id=step,
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("name", default="K01"): vol.All(
                        str, vol.Length(min=1)
                    ),
                    **{vol.Required(key): field for key, field in fields.items()},
                    vol.Required("interval", default=30): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=1440)
                    ),
                }
            ),
        )
