"""Tuya K01 Bluetooth locks."""

import importlib
import logging

DOMAIN = "k01_ble"
PLATFORMS = ["lock", "sensor", "switch", "number", "select", "button"]


async def async_setup(hass, config):
    # The command-line client imports the driver without Home Assistant installed.
    logging.getLogger(f"{__name__}.tuya_ble.tuya_ble").setLevel(logging.WARNING)
    actions = await hass.async_add_import_executor_job(
        importlib.import_module, f"{__name__}.actions"
    )
    actions.register(hass)
    return True


async def async_update_options(hass, entry):
    entry.runtime_data.apply_options()


async def async_setup_entry(hass, entry):
    module = await hass.async_add_import_executor_job(
        importlib.import_module, f"{__name__}.coordinator"
    )
    coordinator = module.KnobCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.schedule_stagger()
    entry.async_on_unload(entry.add_update_listener(async_update_options))
    return True


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
