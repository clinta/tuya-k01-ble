from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory

from .entity import KnobEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            Setting(entry, "auto_lock", "Auto-lock"),
            Setting(entry, "do_not_disturb", "Do not disturb"),
        ]
    )


class Setting(KnobEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self):
        return self.value

    async def async_turn_on(self, **kwargs):
        await self.set_switch(True)

    async def async_turn_off(self, **kwargs):
        await self.set_switch(False)

    async def set_switch(self, enabled):
        action = "auto-lock" if self.key == "auto_lock" else "dnd"
        await self.coordinator.set_value(
            action, "on" if enabled else "off", self.key, enabled
        )
