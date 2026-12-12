import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.helpers.service import async_register_platform_entity_service

from . import DOMAIN


def register(hass):
    member = {
        vol.Required("member"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100))
    }
    slot = {vol.Required("slot"): vol.All(vol.Coerce(int), vol.Range(min=0, max=254))}
    label = vol.All(str, str.strip, vol.Length(max=64))
    for name, schema in (
        ("members", {}),
        ("access_log", {}),
        ("enroll", {**member, vol.Optional("name"): label}),
        ("rename", {**member, **slot, vol.Required("name"): label}),
        ("revoke", {**member, **slot, vol.Required("confirm"): bool}),
        ("disable", member),
        ("permanent", member),
        ("schedule", {**member, vol.Required("start"): str, vol.Required("end"): str}),
    ):
        async_register_platform_entity_service(
            hass,
            DOMAIN,
            name,
            entity_domain="lock",
            func=f"async_{name}",
            admin_only=True,
            schema=schema,
            supports_response=SupportsResponse.ONLY
            if name in ("members", "access_log", "enroll")
            else SupportsResponse.NONE,
        )
