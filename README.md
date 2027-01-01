# Stickerbox for Home Assistant

> [!WARNING]
> **Under development.** This integration is experimental and changes often.
> It has been tested with one printer and one Bluetooth proxy so far. Expect
> rough edges: labels can come out late or need a reprint while the
> Bluetooth path is being tuned. Don't rely on it for anything important yet.

[![Open your Home Assistant and show the Stickerbox repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=matsck&repository=stickerbox-ha&category=integration)
[![Open your Home Assistant and start setting up Stickerbox.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=stickerbox)

Home Assistant integration for [Stickerbox](https://github.com/matsck/stickerbox),
the self-hosted label printing server for Supvan / Katasymbol T50 printers.

**Status: early and experimental.** Right now it does one thing: it lets
Stickerbox reach its printer through Home Assistant's Bluetooth. The printer
then only has to be in range of an ESPHome Bluetooth proxy (or of Home
Assistant's own adapter), not of the Stickerbox machine. Sensors and print
actions are planned.

## How it works

The integration makes a **bridge key** and offers a small printer bridge in
Home Assistant (`/api/stickerbox/bridge`). Stickerbox's printer service
(supvan-cups) connects to it with that key and can then list the printers
Home Assistant sees, open a link to one, and write to it. Home Assistant
picks the adapter or proxy that hears the printer best.

The link exists only while Stickerbox prints or checks the printer, and is
closed a minute later. A proxy has only a few connection slots, so this
leaves them free in between.

## Install

You need Stickerbox 1.3 or newer (Settings → Home Assistant in Stickerbox).

1. In Stickerbox: Settings → Access → Keys for programs → create a key.
2. In HACS: the *Open in HACS* button above (or *Custom repositories* → add
   `https://github.com/matsck/stickerbox-ha` as an *Integration*), then
   install **Stickerbox** and restart Home Assistant.
   (Without HACS: copy `custom_components/stickerbox` into your
   `config/custom_components/` folder and restart.)
3. The *Add integration* button above (or Settings → Devices & services →
   *Add integration* → **Stickerbox**). Enter
   Stickerbox's address (e.g. `http://labelprinterservice.local`) and the key.
4. The next screen asks whether Stickerbox may print through Home
   Assistant's Bluetooth. If you turn it on, the integration hands Stickerbox
   the bridge key (see Security below).

You can also do step 4 later from the integration's options, or paste the
key into Stickerbox yourself (options → *Show the bridge key*, then in
Stickerbox: Settings → Home Assistant → *Set up by hand*).

**Stickerbox as a Home Assistant app** (experimental): if the Stickerbox app
runs on this Home Assistant, skip steps 1, 3 and 4. After step 2, Home
Assistant shows Stickerbox as discovered under Settings → Devices &
services; confirming it connects the app and hands it the bridge key.

The proxy must allow active connections (ESPHome `bluetooth_proxy:` with
`active: true`, the default).

**Updating from 0.1:** Home Assistant asks for Stickerbox's address and key
once. If you gave Stickerbox an access token before, switch to the bridge
key (Stickerbox's technical reference explains how): a token gives full
access to Home Assistant, the bridge key doesn't.

## Tested with

- One Katasymbol T50M Pro, Home Assistant OS, one ESPHome Bluetooth proxy
  (an Everything Presence Lite): printing works; occasional stalls are being
  looked into
- Automated tests against Home Assistant 2026.2 and 2026.10, including
  end-to-end tests with Stickerbox's printer service (bridge key and access
  token) and a simulated printer

## Security

- **The bridge key opens the printer bridge and nothing else.** It is not a
  Home Assistant token: it gives no access to your devices, data or
  settings. The bridge itself reaches **Supvan label printers only**
  (recognised by their address prefix or name) and opens links only on
  their printer services, so it can't write to other Bluetooth devices.
  Whoever holds the key could reach label printers near your proxies.
- Handing the key to Stickerbox is off by default and needs your
  confirmation, with a warning. The options replace the key (the old one
  stops working at once) or turn the bridge off (Stickerbox forgets the key,
  the bridge gets a new one).
- Wrong keys count as failed logins: Home Assistant shows its "Login attempt
  failed" notification, and bans the address if its IP ban is on.
- A link can only be used by the connection that opened it, at most four
  links exist at once and one per printer, and a connection that goes quiet
  for 2 minutes is closed. All input is checked (addresses, UUIDs, hex data
  up to 1 KB, message size).
- The older way in (Home Assistant's own websocket API, for
  administrators) still works for setups from 0.1, with the same printer
  limits.

## Contributing

Contributions are welcome. This code was written with AI (Claude) and tested
on the hardware listed above. Feedback from people with other printers,
proxies or setups is especially helpful: open an issue with what you tried
and the log lines from Home Assistant and from `journalctl -u
supvan-printer-app`.

## License

GPL-3.0-or-later, like Stickerbox. See [LICENSE](LICENSE).
