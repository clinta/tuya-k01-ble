# Tuya K01 BLE

Control Tuya K01 fingerprint door knobs over Bluetooth from **Home Assistant**
or a **Linux command line**. Once you have the device credentials, the lock
works locally without a phone, Tuya gateway or cloud connection.

Check the product ID `jy0o3mwz` and category `jtmspro` before installing.
Other Tuya locks can look identical and use different Bluetooth commands.

## Install with HACS

Add this repository as a **custom integration** in the
[Home Assistant Community Store (HACS)](https://www.hacs.xyz/docs/faq/custom_repositories/).

1. Open **HACS** in Home Assistant. Select the three dots at the top right,
   then **Custom repositories**.
2. Paste `https://github.com/clinta/tuya-k01-ble` into **Repository**,
   choose **Integration** as the type, and select **Add**.
3. Search HACS for **Tuya K01 Bluetooth**, open it, select **Download**,
   and restart Home Assistant when the download finishes.
4. Go to **Settings → Devices & services → Add integration** and search for
   **Tuya K01 Bluetooth**. Choose **Enter device credentials from Tuya API
   Explorer** and follow the [credential guide](docs/home-assistant.md#get-the-credentials-without-a-cli).
   Repeat this step for each knob.

Enable Bluetooth in Home Assistant and use a local adapter or an ESPHome
proxy with active connections enabled. Choose **Refresh** on the device
page to check the connection. A physical proxy has not yet been tested.

## Other setup options

- **[Manual Home Assistant installation](docs/home-assistant.md#install)** —
  Copy the integration into your configuration directory without HACS.
- **[Linux CLI](docs/cli.md)** — Run `./setup.sh`, then `./knob add` and
  `./knob status`. Existing profiles in `~/.config/bt-doorknob/` still work.
- **[Find your credentials](docs/home-assistant.md#get-the-credentials-without-a-cli)** —
  Link your app account to your Tuya developer project and retrieve the
  per-device values. Keep profiles, API responses and access logs private.

## What works

Lock and unlock, check battery and motor state, set auto-lock and its delay,
change volume, and toggle Do Not Disturb. You can also enroll and revoke
fingerprints, disable a member without deleting their prints, set an access
window and retrieve pending access events.

On the tested K01, timed access started and expired with Bluetooth
disconnected. A fingerprint can appear valid while its schedule denies
entry. A locked motor report cannot confirm whether the door is closed.
Keep another means of entry while testing.

## Development

The CLI and Home Assistant use the same [K01 driver](custom_components/k01_ble/driver.py).
The [protocol notes](docs/protocol.md) cover device reports and offline tests.
The bundled [Tuya-BLE transport](https://github.com/ShonP40/Tuya-BLE/tree/ea8219a6de4bba05dacaeddaa6a01e435c856b65)
includes its [MIT license](custom_components/k01_ble/tuya_ble/LICENSE).

After running `./setup.sh`, use `.venv/bin/python -m unittest -v` for the
offline driver and CLI tests. The [Home Assistant smoke test](docs/home-assistant.md#verification)
runs in a separate Core environment.


## License

[MIT](LICENSE). The bundled Tuya-BLE transport retains its
[original copyright and license](custom_components/k01_ble/tuya_ble/LICENSE).
