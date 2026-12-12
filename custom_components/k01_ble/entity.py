from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN


class KnobEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry, key, name):
        super().__init__(entry.runtime_data)
        self.key = key
        address = self.coordinator.profile.address
        self._attr_name = name
        self._attr_unique_id = f"{address}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, address)},
            connections={(CONNECTION_BLUETOOTH, address)},
            manufacturer="Tuya",
            model="K01",
            sw_version=self.coordinator.firmware,
            name=entry.title,
        )

    @property
    def value(self):
        return self.coordinator.data.get(self.key)
