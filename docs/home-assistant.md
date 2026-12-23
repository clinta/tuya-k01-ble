# Tuya K01 Bluetooth for Home Assistant

This custom integration creates a native lock device for each Tuya K01
(`jy0o3mwz`, `a0wnqgxs` or `cckgvpnn`, category `jtmspro`). It runs inside Home Assistant Core and
uses the Bluetooth integration. No separate container, phone, running CLI,
Tuya gateway or cloud connection is needed for control.

## Get the credentials without a CLI

You need the lock paired to your own Smart Life or Tuya Smart account,
a Tuya developer project linked to that account, and a browser. You can
do the entire setup without installing Python or creating a JSON file.
If your project already lists the lock, skip to **Find the device values**.

### Link your app account

1. Sign in to the [Tuya Developer Platform](https://platform.tuya.com/).
   Under **Cloud → Cloud Project → Project Management**, open a project
   or choose **Create Cloud Project**. Choose **Smart Home** as the
   development method and a data center serving your app account's region.
   Check that IoT Core and Smart Home Basic Service are authorized and
   available. Tuya may require a trial or subscription for API access.
   See [Tuya's project setup guide](https://developer.tuya.com/en/docs/developer/apply-cloud-api-key?id=Kff30z8sv62ah).
2. Open the project and go to **Devices → Link App Account → Add App
   Account → Tuya App Account Authorization**. Scan the QR code using
   the app that owns the lock and approve the link. Tuya also calls this
   [Link Tuya App Account](https://developer.tuya.com/en/docs/iot/link-devices?id=Ka471nu1sfmkl).
3. Confirm that the correct lock appears under **Devices → All Devices**.
   If it is missing, check the linked account, selected home and data center
   before continuing.

### Find the device values

1. In Smart Life, open the knob, tap the pencil in the upper right, then
   **Device Information**. Copy **Virtual ID** and **Mac**. Use the knob's
   address, never the gateway or proxy address. Back out to the home screen
   so the app releases the Bluetooth connection.
2. In **Devices → All Devices**, match the **Device ID** to the Virtual ID.
   A Bluetooth-only lock can show **Offline** here and still work locally.
3. Open **API Explorer** in the developer console. Check **Switch Project**,
   the data center and the **IoT Core** API group. Search for **Query Device
   Details** under **Device Management**. Choose the single-device query,
   not the similarly named bulk query. Paste the Virtual ID into
   `device_id` and select **Submit Request**.
4. Read `result` under **Debugging Result**. Check that `id` matches the
   Virtual ID, then check the product and category below. Your app's name
   for the knob can appear under `custom_name` while `name` is generic.
   Ignore any example response with a different ID.
5. Under **Device Control**, open **Query Properties**
   (`GET /v2.0/cloud/thing/{device_id}/shadow/properties`). Enter the same
   `device_id`, leave `codes` blank and select **Submit Request**. In
   `result.properties`, find the item whose `code` is `ble_unlock_check`.
   Copy just its `value`, preserving
   any trailing `=` characters. Leave it base64 encoded. See Tuya's
   [API list](https://developer.tuya.com/en/docs/iot/authentication-app-package?id=Kdjhfsuoj5ffj).

| Home Assistant field | Source | Expected format |
| --- | --- | --- |
| Bluetooth MAC | Device Information → MAC | Six hex pairs like `AA:BB:CC:DD:EE:FF` |
| Product ID | Device Details → `product_id` | `jy0o3mwz`, `a0wnqgxs` or `cckgvpnn` |
| Category | Device Details → `category` | `jtmspro` |
| Device ID | Device Details → `id` | 16 characters, same as the Virtual ID |
| Device UUID | Device Details → `uuid` | 16 characters |
| Device local key | Device Details → `local_key` | 16 characters |
| Bluetooth unlock value | Query Properties → `ble_unlock_check` → `value` | Base64 string encoding 19 bytes |

If the unlock value is missing, on our test K01 it appeared after a
successful Bluetooth unlock from Smart Life. When safe to do so, try that
once near the knob, let it relock, then repeat Query Properties. If a
query is denied, check the project's service authorizations and IoT Core
plan. If a value is still missing or masked, setup cannot complete with
that response. Never substitute a project Access ID, Access Secret or app
password. Home Assistant needs only per-device values.

Keep credentials, screenshots and API responses out of issues, Git and
chat. Re-pairing a lock can change its credentials.

## Install

1. Enable Bluetooth in Home Assistant. Use a local Bluetooth adapter or an
   [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy/)
   with active connections enabled and a free connection slot. Add the proxy
   to Home Assistant through ESPHome. A scanner that can only forward
   advertisements cannot control this lock.
2. Use the [Home Assistant Marketplace instructions](https://github.com/clinta/tuya-k01-ble#install-from-home-assistant-marketplace)
   or install manually. For manual installation, extract the
   [release asset](https://github.com/clinta/tuya-k01-ble/releases/latest)
   named `k01_ble-<version>.zip` into your Home Assistant configuration
   directory (usually `/config`). If using GitHub's source archive instead,
   copy only `custom_components/k01_ble` into `/config/custom_components/`.
   Verify that `/config/custom_components/k01_ble/manifest.json` exists.
   Restart Home Assistant after either installation method.
3. In **Settings → Devices & services → Add integration**, search for
   **Tuya K01 Bluetooth**. Choose **Enter device credentials from Tuya
   API Explorer**, name the lock and fill in the fields above without
   JSON quotes. Repeat for each lock. If you already have a CLI profile,
   choose **Import an existing CLI profile** instead and paste the contents
   of `~/.config/bt-doorknob/desk.json` or the matching named profile.
4. Choose the polling interval in minutes. The default is 30. Choose 0 for
   manual refresh only. Select **Submit**, then **Finish**.
5. Check the integration entry under **Settings → Devices & services**.
   **Success** means Home Assistant saved the configuration. The first
   Bluetooth read can still be pending. Wait for the device and entities
   to appear, then use **Refresh** to confirm battery level and lock state.

If the entry says **Initializing** or **Failed setup, will retry**, there
may be no Refresh button yet. Close the phone app, move the knob near a
connectable adapter or active proxy and let Home Assistant retry. You do
not need to add the device again. Seeing a Bluetooth advertisement alone
does not establish that the proxy can sustain a connection.

The saved settings contain secrets that allow control of the lock. Use a trusted
Home Assistant connection and protect its configuration storage and backups.
The ZIP contains no profiles. Set the Home Assistant time zone to the lock's
local time zone. Each session answers the lock's clock request.

For an existing ESPHome ESP32 device with the BLE tracker and native API,
the relevant proxy setting is

```yaml
bluetooth_proxy:
  active: true
```

Home Assistant chooses the [connectable adapter](https://developers.home-assistant.io/docs/bluetooth/)
for the address at the start of each session. There is no proxy IP to enter.
To verify a proxy, use Refresh with only that proxy in range of the knob.
A successful local connection alone cannot establish that a proxy works.

## Use

The device provides a **lock**, **battery** sensor, **auto-lock** and
**do not disturb** switches, **auto-lock delay** in seconds, **volume**
selector and **Refresh** button. Normal Home Assistant lock permissions
apply. Limit access to dashboards, scripts and automations that can unlock
the door or change permissions.

Firmware 1.7 reported both 0% and 100% with a fresh battery. Home Assistant
skips the battery sensor for this firmware. An existing entity may appear
unavailable. Other firmware versions still report the full range, including
0%. After a firmware update, reload the integration entry to rediscover
the sensor. The device page shows the version read over Bluetooth.

On the a0wnqgxs variant, a routine refresh may omit motor state and
volume. Home Assistant shows these as unknown until the knob reports
them. Firmware 1.7 sent motor changes during an unlock and automatic
relock, even though it omitted motor state from a fresh status request.
The integration listens for those changes while the connection stays
open. A later refresh without a motor report returns the state to unknown.
A Lock command on an already locked knob may produce no motor report.
Check the physical lock if Home Assistant cannot confirm the command.
Auto-lock is a separate setting and does not establish motor state.

Some knobs occasionally acknowledge a status request and report only
battery. A refresh displays the fields received and marks missing values
unknown. An empty reply produces a separate status error. Lock state comes
from the motor report. Use a door contact sensor to check whether the door
is closed.

After the knob acknowledges a status request, a command waits up to
400 milliseconds for the requested field. On an open connection that
already reported the opposite lock or auto-lock state, the integration
skips the extra status request. A write still needs a matching report
from the knob. Changes made outside Home Assistant may be stale until
the next refresh. After an unlock with auto-lock enabled, the integration
schedules a follow-up read. The integration keeps the connection for up to 12 idle
seconds after Lock, Unlock, a settings change or a manual **Refresh**.
If connections are slow, press **Refresh**, wait for it to finish, then
press **Unlock** within 12 seconds to use the authenticated connection.
The automatic relock check can also reuse the connection and releases it
when finished. Longer auto-lock delays require a new connection.

Unlock and disabling auto-lock expire after 10 seconds if the write has
not yet been sent, including time queued behind other work. Once GATT
transmission begins on an authenticated link before that deadline, the
integration allows a bounded 6-second confirmation window for the command
acknowledgement and matching lock report rather than cancelling mid-write;
it never reconnects to initiate an expired access write. Duplicate or
overlapping access commands in progress on the same lock are rejected.
Different knobs can connect independently. For Unlock and disabling
auto-lock, a Bluetooth connection attempt gets 3.25 seconds when a strong
proxy is available or at least three fresh proxies can connect, 4.9 seconds
when only two weak (`<= −80 dBm`) proxies are available (or when Home
Assistant picks a weak proxy with two or fewer active proxies), and 7 seconds
with a single weak proxy. The estimate uses existing Bluetooth advertisements.
It adds no polling. Home Assistant ranks the adapters and proxies again
on retry. Connection attempts prefer proxies that heard the lock within
30 seconds over stale advertisements, temporarily cool down recently timed-out
proxies for 20 seconds per lock (with immediate fallback if no other proxy is
free), and try each free proxy before repeating one.
If earlier failures pushed the strongest proxy down the list, the first
retry gives it a chance when it has heard the knob within ten seconds,
has a free slot and is not already trying to connect. This preference
applies only to this knob's connection.

When at least two proxies are available, status refreshes and non-access
commands (such as Lock, enabling auto-lock, and settings) rotate across free
proxies, allowing up to eight seconds per connection attempt on strong links or
eleven seconds when the strongest signal or chosen proxy is −80 dBm or weaker.
Routine background refreshes are serialized across all configured K01 locks and
staggered across the polling interval after startup so multiple locks do not
contend for the same Bluetooth proxies at once. Interactive commands stay
outside that shared refresh lock so user lock and unlock actions remain
immediate. If a scheduled
refresh fails to connect once while polling is enabled, the integration keeps
the previous state and schedules one retry in 90 seconds; a second consecutive
miss marks the lock unavailable until the next polling interval. A non-access
command that fails to connect before writing raises an error without marking
the lock unavailable. If a lock, unlock or auto-lock
command arrives during a refresh, the refresh has half a second to
finish before it yields to the command. It uses the new report from
the command or resumes reading if the command did not get a report.
This applies to both scheduled and manual refreshes. It never interrupts
a write or fingerprint enrollment.

If a request expires before the write, it is discarded. You can retry
immediately. An unconfirmed Unlock may have reached the knob. Check the
physical lock and refresh before retrying.

If disabling auto-lock may have reached the knob but cannot be confirmed,
the integration tries to turn auto-lock back on and reports the failed
disable. The first recovery attempt prefers a different free proxy than the
one whose operation was interrupted, falling back immediately if no other
free proxy is available. A failure before the write skips that recovery. In temporary
access scripts, let a failed `switch.turn_off` stop the script. After a
successful disable, the script must still turn auto-lock back on when
access ends.

When enabling auto-lock, the integration makes up to two attempts, each
limited to 30 seconds, with a two-second pause. If neither confirms the
setting, Home Assistant raises a persistent notification. Check the knob
and turn auto-lock on again. A confirmed enable clears that alert. The
integration never retries a sent unlock or disable command.

Enable debug logging for `custom_components.k01_ble` to record candidate
proxy routes, per-attempt connection outcomes, GATT/authentication/command
phase timings, and disconnect completion durations.

Close Smart Life and avoid concurrent CLI sessions if connections fail.
Shorter polling intervals increase battery use.

### Manage members and fingerprints

As an administrator, go to **Settings → Devices & services → Tuya K01
Bluetooth**, find the entry for your knob and choose **Configure** (gear).
The device page has the everyday controls. Access management lives on the
integration entry.

- **View fingerprints and manage access** reads the knob. Select a slot and
  choose **Rename fingerprint** to label it, for example `Sam — left thumb`.
  Clear the field to remove a label.
- **Enroll a fingerprint** lets you enter a name and a member number (1–100).
  Use an unused number for a new ordinary member or the same number to add
  another finger for an existing member. Check the list first. Enrollment
  can grant permanent access. Submit, wait for the reader, then touch and
  lift the same finger six times. The knob assigns the slot.
- **Disable member**, **Grant permanent access** and **Set access window**
  affect every fingerprint belonging to that member. Disabling replaces
  the previous window. Permanent access removes any schedule. The knob
  does not expose the current window or a reliable enabled flag.
- **Delete fingerprint** permanently removes only the selected slot.
- **Change poll interval** updates the background polling interval in minutes
  (`0` for manual refresh only) without restarting Home Assistant or changing
  saved fingerprint names.

Home Assistant stores names per integration entry, slot and member. It does
not read Smart Life or CLI labels. A successful list sync drops names for
missing slots and changed owners. If a different finger replaces the same
slot for the same member outside Home Assistant between reads, check the
label manually. Only the knob holds fingerprint templates.

### Admin actions

In **Developer tools → Actions**, target the individual lock entity.
Use the actual member number from the knob. The CLI's local names are not
transferred to Home Assistant.

| Action | Input and effect |
| --- | --- |
| `k01_ble.members` | Returns fingerprint slots, local names, member IDs and validity flags. A valid slot can still be time restricted. |
| `k01_ble.access_log` | Returns up to 100 recent reports received in memory since setup. Refresh first to collect pending records. |
| `k01_ble.disable` | Sets an expired window for the entire member, retaining fingerprints. |
| `k01_ble.permanent` | Grants unrestricted access to that member. |
| `k01_ble.schedule` | Replaces the member's window. Supply whole seconds and UTC offsets with a future end. |
| `k01_ble.enroll` | Starts permanent enrollment for an ordinary member with an optional `name`. Touch and lift the same finger six times when prompted by the reader. Returns the slot. |
| `k01_ble.rename` | Set the local `name` for a verified `member` and `slot`. Use an empty string to clear it. |
| `k01_ble.revoke` | Permanently deletes a fingerprint. Requires matching member and slot, plus `confirm: true`. |

Enrollment can grant permanent access. Check membership after any interrupted
enrollment before trying again. Schedule changes overwrite previous dates.
Keep another means of entry and test with an ordinary member first.
A schedule acknowledgment confirms receipt. The lock cannot report the
previous schedule or prove enforcement from the slot validity flag.

```yaml
action: k01_ble.schedule
target:
  entity_id: lock.desk
data:
  member: 2
  start: "2027-02-10T09:00:00-05:00"
  end: "2027-02-10T17:00:00-05:00"
```

```yaml
action: k01_ble.members
target:
  entity_id: lock.desk
response_variable: knob_members
```

Actions that return data require a response variable in scripts.
The event bus receives `k01_ble_enrollment` progress and `k01_ble_access`
reports with address, time, event, value and source. Fingerprint values
are slots. The admin access log includes the local name and member known when a report arrived. A delayed report can predate that assignment. Names are omitted from the event bus. Pending records can be old and may be consumed by another
client. Do not treat these as real-time presence triggers or a complete
audit log. Home Assistant may retain events in recorder history.

## Verification

Tested with Home Assistant Core 2026.12 on Python 3.14. We verified
Marketplace installation, manual setup with Tuya API Explorer credentials
and live K01 status reads using a local adapter and an ESPHome Bluetooth
proxy. A manual refresh can take tens of seconds if a connection retries.
Live Home Assistant tests through ESPHome proxies covered unlocking,
manual and automatic relocking, and turning auto-lock off and back on.
Member actions were tested with a simulated lock.

To run the Core smoke test, use an isolated environment with Home Assistant,
its Bluetooth and USB manifest dependencies and aiohasupervisor.
From the repository root run `PYTHONPATH=. python tests/ha_smoke.py`. It
simulates a failed write to verify that the lock becomes unavailable and
recovers with Refresh.

Run `PYTHONPATH=. python tests/ha_proxy.py` in the same environment to
check retry routing. This test exercises Home Assistant's Bluetooth client
with simulated proxies. The per-client retry preference uses habluetooth's
internal backend selection method, so run this test when upgrading
habluetooth.

The bundled transport is from [Tuya-BLE](https://github.com/ShonP40/Tuya-BLE/tree/ea8219a6de4bba05dacaeddaa6a01e435c856b65)
under the MIT license included in the package.
