from homeassistant.components.lock import LockEntity
from homeassistant.exceptions import ServiceValidationError

from .driver import PERMANENT, expired_window, parse_window
from .entity import KnobEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([KnobLock(entry, "unlocked", None)])


class KnobLock(KnobEntity, LockEntity):
    @property
    def is_locked(self):
        return None if self.value is None else not self.value

    async def async_lock(self, **kwargs):
        await self.coordinator.set_value("lock", None, self.key, False)

    async def async_unlock(self, **kwargs):
        await self.coordinator.set_value("unlock", None, self.key, True)

    async def async_members(self):
        async def read(lock, reports, changed):
            slots = await lock.fingerprints()
            return {
                "fingerprints": [
                    {"member": member, "slot": slot, "valid": valid}
                    for slot, (member, valid) in sorted(slots.items())
                ]
            }

        return await self.coordinator.execute(read)

    async def async_access_log(self):
        return {"events": list(self.coordinator.events)}

    async def async_disable(self, member):
        await self.set_window(member, expired_window())

    async def async_permanent(self, member):
        await self.set_window(member, PERMANENT)

    async def async_schedule(self, member, start, end):
        try:
            window = parse_window(start, end)
        except (ValueError, OverflowError, OSError) as exc:
            raise ServiceValidationError(
                "Use increasing ISO timestamps with offsets and whole seconds"
            ) from exc
        await self.set_window(member, window)

    async def set_window(self, member, window):
        async def apply(lock, reports, changed):
            await lock.schedule(member, *window, await lock.fingerprints())

        await self.coordinator.execute(apply)

    async def async_enroll(self, member):
        def progress(stage, count, result):
            self.hass.bus.async_fire(
                "k01_ble_enrollment",
                {
                    "entity_id": self.entity_id,
                    "member": member,
                    "stage": "ready" if stage == 0 else "scan",
                    "count": count,
                    "result": result,
                },
            )

        async def enroll(lock, reports, changed):
            slot = await lock.enroll(member, await lock.fingerprints(), progress)
            return {"member": member, "slot": slot}

        return await self.coordinator.execute(enroll)

    async def async_revoke(self, member, slot, confirm):
        if confirm is not True:
            raise ServiceValidationError("Confirm permanent fingerprint removal")

        async def revoke(lock, reports, changed):
            await lock.revoke(member, slot, await lock.fingerprints())

        await self.coordinator.execute(revoke)
