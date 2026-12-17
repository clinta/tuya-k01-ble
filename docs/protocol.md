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

## Motor state by firmware

DP 47 reports the motor state. On the tested knobs, `true` meant unlocked
and `false` meant locked. DP 33 tells us whether automatic locking is
enabled. It cannot establish the current motor position.

| Product ID | Bluetooth firmware | Result of a fresh status read |
| --- | --- | --- |
| `a0wnqgxs` | 1.7 | Motor state missing |
| `jy0o3mwz` | 2.0 | Home Assistant received a motor state |
| `cckgvpnn` | 2.1 | The full BLE status report included DP 47 |

On 1.7, DPs 36, 76, 33 and 77 arrived after authentication, before
we sent a query. We tested Tuya's [all-DP and selective queries](https://developer.tuya.com/en/docs/iot-device-dev/Callback-BLE?id=Karulz5ody97z)
with command `0x0003` and three payloads (`[]`, `[47]`, and `[33, 47, 31]`,
decimal). The knob acknowledged all three. The only additional field
observed in response was battery (DP 8).

During a live unlock and automatic relock, 1.7 sent DP 47 on both
transitions. Asking for DP 47 while unlocked and again after relocking
produced a battery report each time. The integration therefore leaves
motor state unknown on a fresh connection without DP 47.

## Firmware update evidence

The 1.7 and 2.1 devices both reported hardware version 1.0 and Tuya
protocol 4.2. All three product IDs shared a firmware key in Tuya's
cloud. [Tuya can limit a firmware release by product ID](https://developer.tuya.com/en/docs/iot/firmware-management?id=Kaodpujhzrfuu).
These identifiers alone cannot establish board or image compatibility.

On two connections to the `a0wnqgxs` knob running 1.7, HCI Read Remote
Version Information returned company `0x005D` (Realtek), Link Layer
version `0x0A` (Bluetooth 5.1) and subversion `0x8762`. GATT discovery
showed services `1800`, `1801` and `FD50`. The standard Device Information
service (`180A`) was absent.

The reader assembly was marked `EL605TY`. The visible chip appears to
have eight contacts per side. [Realtek's RTL8762D table](https://www.realmcu.com/en/Products/RTL8762D-Series)
lists the RTL8762DGF (512 KB flash) and RTL8762DGF-VS (1 MB) with that
32-pin package and Bluetooth version. The part marking was obscured. The controller
subversion alone cannot confirm the exact chip or its boot configuration.

The 1.7 device returned a nine-byte response to the initial
[Bluetooth OTA request](https://developer.tuya.com/en/docs/iot-device-dev/OTA_BLE?id=Kawer1ehuv8si).
It indicated acceptance, OTA protocol 3 and a maximum packet size of
512 bytes. The driver's normal response waiter timed out despite the
received frame. No file metadata or firmware bytes were sent. The knob
reconnected and operated normally afterward. The documented OTA protocol
provides no command to read back the installed image.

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
