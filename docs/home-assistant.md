# Tuya K01 Bluetooth for Home Assistant

This custom integration creates a native lock device for each Tuya K01
(`jy0o3mwz`, category `jtmspro`). It runs inside Home Assistant Core and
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

1. In the phone app, open the lock's settings and **Device Information**.
   Find the Bluetooth MAC and Virtual ID. Match that ID to the device in the
   project. Use the knob's MAC, never the gateway or proxy address.
2. Open **Cloud → API Explorer** in the developer console. Select the linked
   project and the data center that lists your lock. Search for **Query
   Device Details** under Device Management, enter the device ID in
   `device_id`, and submit the request. Use the fields inside `result`.
   Check the product and category before proceeding. Other Tuya knobs may
   use different commands.
3. Under Device Control, run **Query Properties** for the same device
   (`GET /v2.0/cloud/thing/{device_id}/shadow/properties`). Find the item
   whose `code` is `ble_unlock_check`. Copy just its `value`, preserving
   any trailing `=` characters. Leave it base64 encoded. See Tuya's
   [API list](https://developer.tuya.com/en/docs/iot/authentication-app-package?id=Kdjhfsuoj5ffj).

| Home Assistant field | Source | Expected format |
| --- | --- | --- |
| Bluetooth MAC | Device Information → MAC | Six hex pairs like `AA:BB:CC:DD:EE:FF` |
| Product ID | Device Details → `product_id` | `jy0o3mwz` |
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
   manual refresh only. Confirm the battery level and motor state with
   **Refresh** before using the lock in an automation.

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

State is the last motor report, not a door contact sensor. Changes made
outside Home Assistant may be stale until the next refresh. After an
unlock with auto-lock enabled, the integration schedules a follow-up read.
A failed command may have reached the knob. Check the physical lock and
refresh before retrying. Close Smart Life and avoid concurrent CLI sessions
if connections fail. Shorter polling intervals increase battery use.

### Admin actions

In **Developer tools → Actions**, target the individual lock entity.
Use the actual member number from the knob. The CLI's local names are not
transferred to Home Assistant.

| Action | Input and effect |
| --- | --- |
| `k01_ble.members` | Returns fingerprint slots, member IDs and validity flags. A valid slot can still be time restricted. |
| `k01_ble.access_log` | Returns up to 100 recent reports received in memory since setup. Refresh first to collect pending records. |
| `k01_ble.disable` | Sets an expired window for the entire member, retaining fingerprints. |
| `k01_ble.permanent` | Grants unrestricted access to that member. |
| `k01_ble.schedule` | Replaces the member's window. Supply whole seconds and UTC offsets with a future end. |
| `k01_ble.enroll` | Starts permanent enrollment for an ordinary member. Touch and lift the same finger six times when prompted by the reader. Returns the slot. |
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
are slots. Pending records can be old and may be consumed by another
client. Do not treat these as real-time presence triggers or a complete
audit log. Home Assistant may retain events in recorder history.

## Verification

Tested with Home Assistant Core 2026.12.2 on Python 3.14. The local
Bluetooth manager read all seven status fields from Test knob. Core setup,
entity controls and member actions were exercised with a simulated lock.
A physical ESPHome proxy and live Home Assistant writes remain unverified.

To run the Core smoke test, use an isolated environment with Home Assistant,
its Bluetooth and USB manifest dependencies, aiohasupervisor and pycryptodome.
From the repository root run `PYTHONPATH=. python tests/ha_smoke.py`. It
simulates a failed write to verify that the lock becomes unavailable and
recovers with Refresh.

The bundled transport is from [Tuya-BLE](https://github.com/ShonP40/Tuya-BLE/tree/ea8219a6de4bba05dacaeddaa6a01e435c856b65)
under the MIT license included in the package.
