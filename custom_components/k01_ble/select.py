from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory

from .driver import VOLUME
from .entity import KnobEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([Volume(entry, "volume", "Volume")])


class Volume(KnobEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def options(self):
        return list(VOLUME)

    @property
    def current_option(self):
        return self.value

    async def async_select_option(self, option):
        await self.coordinator.set_value("volume", option, self.key, option)
