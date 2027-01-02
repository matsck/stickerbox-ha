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

**Status: early and experimental.** It does two things:

- **Shows your printers and the print queue** in Home Assistant, with
  controls to pause the queue and cancel prints.
- **Lets Stickerbox print through Home Assistant's Bluetooth** (optional).
  The printer then only has to be in range of an ESPHome Bluetooth proxy (or
  of Home Assistant's own adapter), not of the Stickerbox machine.

Print actions (templates, text, images) are planned.

## Sensors and controls

Each printer is its own device:

| Entity | Shows |
| --- | --- |
| Online | Whether the printer can be reached; *unknown* when it hasn't been checked for 2½ minutes |
| Problem | On when it needs attention: lid open, out of labels, printhead cooling down. The `reasons` attribute says which |
| Roll | Size of the roll in the printer, e.g. `40 × 30 mm` |
| Labels left | Labels left on the roll, as the roll's tag counts them |
| Battery | `OK`, `Low` or `USB power`. The printer doesn't report a percentage |
| Last checked | When the values above were read |

The **Stickerbox** device has the print queue:

| Entity | Does |
| --- | --- |
| Queued prints, Queued labels | What is printing or waiting |
| Current print | Name of the print that is coming out; its status, message and labels are attributes |
| Pause queue (switch) | On: nothing new goes to the printer. What is printing finishes |
| Cancel current print (button) | Cancels the print that is coming out |
| Cancel all prints (button) | Cancels everything printing or waiting |
| Clear finished prints (button) | Empties Stickerbox's list of finished prints. They can't be reprinted from there afterwards |

**Printing through Home Assistant's Bluetooth:** Stickerbox then checks the
printer only around prints, to keep the proxy's connection free. So *Online*
is *unknown* in between, and the other values are from the last print (see
*Last checked*).

Home Assistant asks Stickerbox every 10 seconds, and every 3 seconds while
prints are in the queue. Jobs that other computers send straight to the
printer aren't part of Stickerbox's queue, so they aren't shown or cancelled
here. If a roll or label count is missing, the roll has no readable tag or
the printer hasn't been reached yet.

## How the Bluetooth bridge works

The integration makes a **bridge key** and offers a small printer bridge in
Home Assistant (`/api/stickerbox/bridge`). Stickerbox's printer service
(supvan-cups) connects to it with that key and can then list the printers
Home Assistant sees, open a link to one, and write to it. Home Assistant
picks the adapter or proxy that hears the printer best.

The link exists only while Stickerbox prints or checks the printer, and is
closed a minute later. A proxy has only a few connection slots, so this
leaves them free in between.

## Install

The Bluetooth bridge needs Stickerbox 1.3 or newer (Settings → Home
Assistant in Stickerbox); the sensors and controls also work with 1.2.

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
runs on this Home Assistant, only step 2 is needed. Home Assistant then shows
Stickerbox as discovered under Settings → Devices & services, or choose *Add
integration* → **Stickerbox** → *Stickerbox app on this Home Assistant*.
Address and key are filled in, and the app gets the bridge key. To change
from a server to the app: the integration's ⋮ → *Reconfigure*.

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
  token) and a simulated printer. The sensors and queue controls are tested
  against the real Stickerbox server with a simulated printer, and haven't
  run on real hardware yet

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
  the bridge gets a new one). Deleting the integration makes Stickerbox
  forget the key too, if it can be reached.
- Wrong keys count as failed logins: Home Assistant shows its "Login attempt
  failed" notification, and bans the address if its IP ban is on. The right
  key while the integration isn't loaded is refused, but doesn't count.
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
