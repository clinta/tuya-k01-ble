from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory

from .entity import KnobEntity


async def async_setup_entry(hass, entry, async_add_entities):
    if not entry.runtime_data.supports_battery:
        return
    async_add_entities([Battery(entry, "battery_percent", "Battery")])


class Battery(KnobEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return self.value if self.coordinator.supports_battery else None
