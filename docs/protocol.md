# K01 Bluetooth protocol notes

The transport uses Tuya FD50 notifications and authenticated V4 commands.
The K01 reports battery (8), volume (31), reverse_lock (32), automatic lock
(33), delay (36), motor state (47) and Do Not Disturb (76). The app's Remote Unlock toggle is for gateway access, including voice
unlock. On the desk K01, switching it off and back on left all seven BLE
status fields unchanged, including reverse_lock. This rules out using that
field as the toggle. It does not establish whether an additional policy or
key is stored on the knob. Manual lock uses 46. Bluetooth unlock
uses the driver's device-specific verifier support.

The [Tuya BLE lock DP reference](https://developer.tuya.com/en/docs/iot/ble?id=K9ow3vcpn71ua)
describes fingerprint sync (54), enrollment (1), deletion (2), time-limited
passwords and gateway unlocking. This fingerprint-only knob has no keypad.
The CLI does not manage gateway permissions, weekly schedules, Smart Scenes,
scheduled muting or firmware. Other product IDs are rejected before connection.

## Access window tests

**Earlier test with the old 24-byte format.** The desk knob acknowledged
a member validity change (DP 3) but logged a successful offline fingerprint
unlock 72 seconds after the requested deadline. Its slot was still valid on
reconnection. A second window ending a day earlier also allowed access.
Use `revoke` and check `members` to withdraw access.

**The current CLI and Smart Life both enforced a future start offline.**
We tested each separately on Test knob with an ordinary family member
(member 2, slot 1) and a one-hour window starting the following day.
With both phone and workstation disconnected, the spare
finger was denied while the permanent admin finger still worked. The knob
reported `valid: true` for both slots before and after the attempt. This flag
alone cannot tell whether a fingerprint is allowed to unlock right now.
Restoring Permanent let the same finger unlock again without re-enrollment.

**Automatic start and expiration worked offline.** With the current CLI
format, we set a two-minute window from 23:47 to 23:49 Eastern on
December 11, 2026. Without reconnecting, the same spare finger was denied
before the window, unlocked during it and was denied after it. The admin
finger still worked after expiration. This checks enforcement on either
side of the boundaries, without measuring exact clock precision.

## Member schedule comparison

The Smart Life capture on this K01 used a 25-byte DP 3 value. It contained
the five-byte member header, two big-endian Unix timestamps and twelve
zero bytes. Our earlier test sent eleven trailing zeros. Smart Life also
incremented its V4 write counter on successive commands. Both variants got
the same success response. The offline tests compare the current encoder
against the captured Custom and Permanent writes byte for byte.
