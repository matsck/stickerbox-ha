# Stickerbox for Home Assistant

> [!WARNING]
> **Under development.** This integration is experimental and changes often.
> It has been tested with one printer and one Bluetooth proxy so far. Expect
> rough edges: labels can come out late or need a reprint while the
> Bluetooth path is being tuned. Don't rely on it for anything important yet.

Home Assistant integration for [Stickerbox](https://github.com/matsck/stickerbox),
the self-hosted label printing server for Supvan / Katasymbol T50 printers.

**Status: early and experimental.** Right now it does one thing: it lets
Stickerbox reach its printer through Home Assistant's Bluetooth. The printer
then only has to be in range of an ESPHome Bluetooth proxy (or of Home
Assistant's own adapter), not of the Stickerbox machine. Sensors and print
actions are planned.

## How it works

Stickerbox's printer service (supvan-cups) connects to Home Assistant's
websocket API with an access token. This integration adds three commands
there: list the printers Home Assistant sees, open a link to one, and write
to it. Home Assistant picks the adapter or proxy that hears the printer best.

The link exists only while Stickerbox prints or checks the printer, and is
closed a minute later. A proxy has only a few connection slots, so this
leaves them free in between.

## Install

1. In HACS: *Custom repositories* → add `https://github.com/matsck/stickerbox-ha`
   as an *Integration*, then install **Stickerbox** and restart Home Assistant.
   (Without HACS: copy `custom_components/stickerbox` into your
   `config/custom_components/` folder and restart.)
2. Settings → Devices & services → *Add integration* → **Stickerbox**.
3. Your profile → Security → *Long-lived access tokens* → create one. It has
   to belong to an administrator: the commands are admin-only.
4. On the Stickerbox machine, follow "Printing through Home Assistant's
   Bluetooth" in Stickerbox's technical reference: store the token, set
   `SUPVAN_TRANSPORT=ha` and `SUPVAN_HA_URL`, restart supvan-printer-app.

The proxy must allow active connections (ESPHome `bluetooth_proxy:` with
`active: true`, the default).

## Tested with

- One Katasymbol T50M Pro, Home Assistant OS, one ESPHome Bluetooth proxy
  (an Everything Presence Lite): printing works; occasional stalls are being
  looked into
- Automated tests against Home Assistant 2026.2 and 2026.10, including an
  end-to-end test with Stickerbox's printer service and a simulated printer

## Security

- The commands are available to administrators only.
- A link can only be used by the websocket connection that opened it, at
  most four links exist at once, and one per printer.
- All input is checked (addresses, UUIDs, hex data up to 1 KB).
- Closing the connection ends the link, so a crashed client can't keep a
  proxy slot.

## Contributing

Contributions are welcome. This code was written with AI (Claude) and tested
on the hardware listed above. Feedback from people with other printers,
proxies or setups is especially helpful: open an issue with what you tried
and the log lines from Home Assistant and from `journalctl -u
supvan-printer-app`.

## License

GPL-3.0-or-later, like Stickerbox. See [LICENSE](LICENSE).
