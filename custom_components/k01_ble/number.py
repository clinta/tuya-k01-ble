from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTime

from .entity import KnobEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([Delay(entry, "delay_seconds", "Auto-lock delay")])


class Delay(KnobEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 1
    _attr_native_max_value = 1800
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    @property
    def native_value(self):
        return self.value

    async def async_set_native_value(self, value):
        await self.coordinator.set_value("delay", int(value), self.key, int(value))
