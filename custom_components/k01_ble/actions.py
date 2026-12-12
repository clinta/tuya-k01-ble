import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.helpers.service import async_register_platform_entity_service

from . import DOMAIN


def register(hass):
    member = {
        vol.Required("member"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100))
    }
    for name, schema in (
        ("members", {}),
        ("access_log", {}),
        ("enroll", member),
        (
            "revoke",
            {
                **member,
                vol.Required("slot"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=254)
                ),
                vol.Required("confirm"): bool,
            },
        ),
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
