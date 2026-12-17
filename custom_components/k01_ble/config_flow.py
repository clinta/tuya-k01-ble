"""Configure a K01 with per-device credentials or an existing profile."""

import json

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from . import DOMAIN
from .driver import Profile, parse_window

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

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return MemberOptions()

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


class MemberOptions(OptionsFlow):
    """Use the same admin actions as Developer Tools for the selected lock."""

    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init", menu_options=["manage", "enroll", "polling"]
        )

    async def call(self, action, **data):
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "lock", DOMAIN, f"{self.config_entry.unique_id}_unlocked"
        )
        if not entity_id or not self.hass.states.get(entity_id):
            raise HomeAssistantError("Lock is unavailable")
        response = action in ("members", "enroll")
        result = await self.hass.services.async_call(
            DOMAIN,
            action,
            {"entity_id": entity_id, **data},
            blocking=True,
            return_response=response,
        )
        if response:
            if not result or entity_id not in result:
                raise HomeAssistantError("Lock returned no response")
            return result[entity_id]

    async def async_step_manage(self, user_input=None):
        if user_input is None:
            try:
                rows = (await self.call("members"))["fingerprints"]
            except HomeAssistantError:
                return self.async_abort(reason="read_failed")
            if not rows:
                return self.async_abort(reason="empty")
            self.rows = {str(row["slot"]): row for row in rows}
        else:
            self.row = self.rows[user_input["slot"]]
            self.action = user_input["action"]
            return await self.async_step_confirm()
        choices = [
            {
                "value": slot,
                "label": f"Member {row['member']} · Slot {slot} · {row['name'] or 'Unnamed'}"
                + ("" if row["valid"] else " (invalid)"),
            }
            for slot, row in self.rows.items()
        ]
        return self.async_show_form(
            step_id="manage",
            data_schema=vol.Schema(
                {
                    vol.Required("slot"): selector.SelectSelector(
                        {"options": choices, "mode": "list"}
                    ),
                    vol.Required("action"): selector.SelectSelector(
                        {
                            "options": [
                                {"value": "rename", "label": "Rename fingerprint"},
                                {"value": "disable", "label": "Disable member"},
                                {
                                    "value": "permanent",
                                    "label": "Grant permanent access",
                                },
                                {"value": "schedule", "label": "Set access window"},
                                {"value": "revoke", "label": "Delete fingerprint"},
                            ]
                        }
                    ),
                }
            ),
        )

    async def async_step_confirm(self, user_input=None):
        member, slot = self.row["member"], self.row["slot"]
        errors = {}
        if user_input is not None:
            data = {"member": member}
            if self.action == "rename":
                data.update(slot=slot, name=user_input.get("name", "").strip())
                if len(data["name"]) > 64:
                    errors["name"] = "long_name"
            elif not user_input.get("confirm"):
                errors["confirm"] = "confirm"
            elif self.action == "revoke":
                data.update(slot=slot, confirm=True)
            elif self.action == "schedule":
                data.update(start=user_input["start"], end=user_input["end"])
                try:
                    parse_window(data["start"], data["end"])
                except (ValueError, OverflowError, OSError):
                    errors["base"] = "window"
            if not errors:
                try:
                    await self.call(self.action, **data)
                except HomeAssistantError:
                    return self.async_abort(reason="unconfirmed")
                return self.async_create_entry(title="", data=None)
        fields = {}
        if self.action == "rename":
            fields[
                vol.Optional("name", description={"suggested_value": self.row["name"]})
            ] = str
        else:
            if self.action == "schedule":
                fields.update({vol.Required("start"): str, vol.Required("end"): str})
            fields[vol.Required("confirm", default=False)] = bool
        return self.async_show_form(
            step_id="confirm",
            errors=errors,
            data_schema=vol.Schema(fields),
            description_placeholders={
                "member": str(member),
                "slot": str(slot),
                "effect": {
                    "rename": "Save a name in Home Assistant only. Leave blank to clear it.",
                    "disable": "Disable all fingerprints for this member by replacing the access window with an expired one.",
                    "permanent": "Grant permanent access to all fingerprints for this member. This removes any schedule.",
                    "schedule": "Replace the schedule for all fingerprints for this member. Include UTC offsets, for example 2027-02-10T09:00:00-05:00.",
                    "revoke": "Permanently delete only this fingerprint from the lock. Restoring it requires enrollment.",
                }[self.action],
            },
        )

    async def async_step_enroll(self, user_input=None):
        errors = {}
        if user_input is not None:
            name = user_input.get("name", "").strip()
            if not user_input["confirm"]:
                errors["confirm"] = "confirm"
            elif len(name) > 64:
                errors["name"] = "long_name"
            else:
                try:
                    result = await self.call(
                        "enroll", member=int(user_input["member"]), name=name
                    )
                except HomeAssistantError:
                    return self.async_abort(reason="unconfirmed")
                return self.async_create_entry(
                    title="",
                    data=None,
                    description="enrolled",
                    description_placeholders={
                        "slot": str(result["slot"]),
                        "member": str(result["member"]),
                    },
                )
        return self.async_show_form(
            step_id="enroll",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("member"): selector.NumberSelector(
                        {"min": 1, "max": 100, "step": 1, "mode": "box"}
                    ),
                    vol.Optional("name"): str,
                    vol.Required("confirm", default=False): bool,
                }
            ),
        )

    async def async_step_polling(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **self.config_entry.options,
                    "interval": user_input["interval"],
                },
            )
        current = self.config_entry.options.get(
            "interval", self.config_entry.data["interval"]
        )
        return self.async_show_form(
            step_id="polling",
            data_schema=vol.Schema(
                {
                    vol.Required("interval", default=current): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=1440)
                    ),
                }
            ),
        )
