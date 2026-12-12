from homeassistant.components.button import ButtonEntity

from .entity import KnobEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([Refresh(entry, "refresh", "Refresh")])


class Refresh(KnobEntity, ButtonEntity):
    _attr_icon = "mdi:refresh"

    @property
    def available(self):
        return True

    async def async_press(self):
        await self.coordinator.async_refresh()
