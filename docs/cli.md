# Tuya K01 BLE command line

Run these commands from the repository root. The default profile is `desk`.
The CLI was tested on Linux with BlueZ and Python 3.13.

## Setup

On a fresh checkout, install Python 3.11+, uv and BlueZ, then
run `./setup.sh`. It installs the dependencies into a project-local virtual
environment. Follow the [Tuya developer project walkthrough](home-assistant.md#get-the-credentials-without-a-cli)
to get the Bluetooth address and device credentials. Create the default profile
once with `./knob add`, then run `./knob status`. Skip profile creation if
you already have a working profile.

## Commands

```sh
./knob scan
./knob probe AA:BB:CC:DD:EE:FF
./knob status
./knob unlock
./knob lock
./knob auto-lock on       # on or off
./knob delay 5            # 1–1800 seconds
./knob volume normal      # normal or mute
./knob dnd off            # on or off
./knob watch --seconds 60
```

Run `./knob -v status` to see elapsed discovery and authentication times on
stderr. No touch is normally needed. The workstation has seen gaps of over
30 seconds between reports. Targeted discovery waits up to 60 seconds.
If the initial status exchange times out or the Bluetooth connection fails
during setup, the CLI scans again and retries setup once. The retry stops
before any control command. Close Smart Life if it holds the connection.

The separate `scan` command lists nearby FD50 devices, including other
products. Its eight-second sample may miss an intermittently visible lock.
Probe checks the GATT service and characteristics without sending commands.

Output is JSON. Status waits for the motor, battery and settings and warns
on stderr about missing fields. Treat omitted fields as unknown. The motor
report `unlocked: false` means the knob reports locked. It cannot tell whether
the door is shut. Commands wait for a matching device report. A timeout leaves
the result uncertain, so check status before retrying. Watch prints changes
and recognized event codes during a single connection. It does not retrieve
history. A phone or gateway may compete for the connection.

## Fingerprints and members

Run `./knob members` for a fresh list from the knob. Each entry includes a
numeric member ID, optional workstation label and fingerprint slots with a
validity flag. A member can have several slots, including slot 0.

- `./knob label MEMBER_ID "Name"` adds or renames a local label. Use an empty
  string to clear it. Labeling does not grant access.
- `./knob enroll MEMBER_ID` starts permanent fingerprint enrollment for an
  ordinary member. Touch and lift the same finger when prompted. The K01
  requested six scans. The CLI checks for a new valid slot. If it times out
  or you interrupt it, check `members` before trying again.
- `./knob revoke MEMBER_ID SLOT --confirm` permanently removes one fingerprint.
  The CLI checks the owner first and verifies removal by syncing again.
  Review the slot and ensure you have another means of access.

Use a verified **fingerprint member ID** (1–100). The number in Bluetooth
unlock credentials can correspond to a different person. Smart Life can
associate a newly enrolled fingerprint with an existing family member when
it next syncs. An ID missing from the BLE list can still belong to someone
who has no fingerprints. To establish a mapping, compare the list before
and after adding a known finger in Smart Life. Labels are local to this
computer. BLE exposes the credential assignments, not the Tuya household
directory, invitations or account permissions. Fingerprint images and
templates are never requested by this CLI.

### Disable a member without deleting fingerprints

```sh
./knob disable MEMBER_ID
./knob schedule MEMBER_ID --permanent
```

`disable` replaces the member's schedule with a one-hour window that ended
24 hours ago. On the desk K01, the ordinary member's previously working
finger was denied immediately after disconnect while the admin finger
still worked. This applies to the whole member. Keep another way in.

The second command grants Permanent access. To restore a custom window,
use `schedule --window` with its original dates instead. The CLI cannot
read back the prior schedule. A later schedule write can restore access.
Use `revoke` to delete a specific fingerprint.

The K01 also acknowledged DP 49 and DP 50 writes, but the spare finger
still unlocked after each. The CLI uses the schedule for this reason.

## Clock and expiration

`./knob clock` waits for a clock request and prints the workstation time
when the reply was sent. The desk K01 requests Unix milliseconds after BLE
authentication. All authenticated commands answer automatically with the
workstation clock and current local UTC offset, including daylight saving.
Use a time-synchronized workstation set to the lock's time zone. No clock
readback is available. A successful write does not measure the knob's drift.
Discovery, probe and local database operations do not set the clock.

## Schedule access

```sh
./knob schedule MEMBER_ID --window 2027-02-10T09:00:00-05:00 2027-02-10T17:00:00-05:00
./knob schedule MEMBER_ID --permanent
```

Tested with an ordinary member on the desk K01. The command
replaces the whole member's access window. Permanent removes time restrictions.
The CLI requires an enrolled fingerprint and a successful clock reply.
Supply whole seconds and a UTC offset. A future start can deny immediate
access. Keep another means of entry. The response only confirms receipt.
Do not rely on an expiration without checking actual behavior. The app may
show a different schedule because the CLI does not update Tuya's cloud.

## Access history

`./knob logs` connects to receive pending reports and prints up to 100 saved
events, newest first. `./knob logs --local --limit 10` works without the knob.
Each JSON line includes UTC time, event, numeric value and source. For a
fingerprint the value is the hardware slot. A slot can be reused, so the
current owner is not necessarily the person who used it in the past.
Device timestamps come from the knob. Live events use the computer clock.

Authenticated commands save recognized events to a private SQLite file next
to the profile. Identical timestamped reports are deduplicated. The database
also stores local labels. Events persist until you remove the database.
The K01 delivered a cached fingerprint unlock on reconnection. Later sessions
did not replay it. Treat this as a pending queue, not a complete audit trail.
Connecting here can consume events before Smart Life sees them, and vice
versa. The CLI does not fetch cloud logs. It recognizes fingerprint, BLE,
remote and alarm reports. Only the offline fingerprint event was verified.

## Add another matching knob

Follow the [Tuya developer project walkthrough](home-assistant.md#get-the-credentials-without-a-cli)
to collect the Bluetooth address and device values. Run `./knob -n office add`
and follow the prompts. Use `./knob -n office status` to verify the device.
Each knob requires its own profile.

Profiles are plaintext secrets under `~/.config/bt-doorknob/` with mode 0600.
Anyone who can read a profile can potentially control that knob within BLE
range. Keep them out of version control. The add command refuses to overwrite
existing profiles. Re-pairing may require obtaining fresh credentials.
