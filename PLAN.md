# Apple TV Siri Remote (A1962, gen 1) on Linux — Plan & Status

## Goals
1. **Minimum:** use the remote's built-in mic; Siri button = push-to-talk (held → a keyboard key of my choosing held via uinput, plus mic audio exposed as a PipeWire source).
2. **Stretch:** touchpad as mouse pointer, including clicks.
3. **Stretch 2:** Vol+/Vol− act as presentation forward/back.

## Status (2026-10-20)
- Adapter: TP-Link **UB500** (`2357:0604`), HCI 5.1, LE. Remote paired/trusted: `48:A9:1C:79:EB:D7`.
- **Phase 1 mostly done.** Wake + buttons + touch + full lossless audio all confirmed (see Findings). Captures in `captures/`; `probe.py` (D-Bus probe), `decode_test.py` (hex frames → WAV).
- System changes made:
  - hog plugin disabled via systemd drop-in `/etc/systemd/system/bluetooth.service.d/nohog.conf` (`bluetoothd -P hog`). Note: `DisablePlugins=` in main.conf is **not** a valid key in BlueZ 5.85 (logged as unknown); plugin name is `hog`, not `hogp`.
  - `/etc/bluetooth/main.conf` `[LE]`: `MinConnectionInterval=6`, `MaxConnectionInterval=12` (7.5–15 ms). Required re-pairing to take effect (kernel keeps per-device conn params from pair time).
- **Phase 2 (minimum bar) working (2026-10-20).** `siriremote.py` runs as `siri-remote.service` (system unit, `User=stlhood`, `SupplementaryGroups=uinput`, `AmbientCapabilities=CAP_NET_RAW`). Siri held → `KEY_F2` via uinput; mic → PipeWire virtual source `siri_remote_mic` ("Siri Remote"). Verified live.
  - Settings in `config.toml` (`ptt_key`, `next_key`, `prev_key`); change, then `sudo systemctl restart siri-remote`. How-to in README.md ("Changing keys"). Logs: `journalctl -u siri-remote -f`.
  - Deploy files in `deploy/` (`install.sh`, unit, udev rule, PipeWire conf → `~/.config/pipewire/pipewire.conf.d/siri-remote-mic.conf`).
  - Consumer: Television electron app in `~/television-internal` (hotkey matched on its own window only via `before-input-event`, so F2 works only when focused; mic chosen by label in its Settings).
- **Phase 4 implemented:** Vol+/− → Right/Left, always on.
- **Phase 3 implemented:** touchpad → separate uinput mouse "Siri Remote Touchpad" (1 finger = move, click = left, 2-finger click = right, 2-finger slide = hi-res scroll). Tunables in `config.toml`. Tested offline by replaying `captures/touch2.log` through `Touchpad`, then live (2026-10-20). Click deadzone (`touch_deadzone`) added after live test; scrolling set to wheel-style.

## Findings (gen 1, this remote)
- GATT handles match Yanndroid: wake = write `0xAF` to char `0x001c` (value `0x001d`); data = notify on char `0x0022` (value `0x0023`). Battery `0x0027` (`0x64`=100%), charge `0x002a` (`0xAF` discharging). Vendor service `8341f2b4-…` at `0x0032` unused so far.
- **Buttons:** 2-byte packet `00 BB`, BB bitmask: `01` TV, `02` Vol+, `04` Vol−, `08` Play/Pause, `10` Siri, `20` Menu; `00 00` = release. Touchpad click not seen as a button packet — look in touch packets.
- **Touch:** 13-byte (1 finger) / 20-byte (2 fingers) packets: `[fingers] [buttons] 32 [time u16le]`, then per finger `[state] [3 bytes: x = s12(b0 | (b1&0xf)<<8), y = s12(b1>>4 | b2<<4)] [3 pressure/size bytes] [flags]` (the 2-finger packet is cut at 20 bytes). X grows rightwards (≈ −1820 left … −195 right), Y grows towards the top (≈ +600 top … −1070 bottom). **Contact = pressure bytes nonzero**; they go `00 00 00` on lift; the state byte's bits are not a reliable contact flag. Touchpad click = `0x80` in the buttons byte of touch packets. ~66 packets/s at the 15 ms interval.
- **Audio:** while Siri held, 101-byte notifications: `10 BB xx xx SS SS LL` + Opus frame (`LL` bytes, TOC `b8`) + junk padding. BB = button byte (Siri held=`10`), SS = u16le seq. **Opus CELT-only WB, 48 kHz mono, 20 ms/frame (960 samples).** Decodes cleanly with libopus.
- **MTU problem:** remote answers Exchange MTU with **23** but sends 101-byte notifications anyway. bluetoothd reads the ATT socket with an MTU-sized buffer, so D-Bus only ever shows the first 20 bytes. Full frames visible only at HCI level (btmon / HCI monitor socket).
- **Reconnect:** with hog disabled nothing auto-connects the remote after it sleeps; the daemon keeps a `Device1.Connect()` pending and re-wakes (StartNotify + `0xAF`) on every connection.
- **PipeWire:** WirePlumber won't route a playback stream into an `Audio/Source/Virtual` node; the daemon starts `pw-cat` with `node.autoconnect=false` and links it with `pw-link`.
- **Frame loss:** at the default 45 ms connection interval the remote fits ~1 frame per event and drops ~38%. At 15 ms: 0 loss (262/262 contiguous).

## Machine facts
- Ubuntu 26.04.1, kernel 7.0.0-38, GNOME on **Wayland**
- BlueZ 5.85 (`bluetoothctl`, `btmon` present); PipeWire (`pw-cat`, `pw-cli`); `pactl` absent
- `libopus.so.0` installed; `opusdec` absent
- Python 3.14.4; **not installed:** `python3-evdev`, `python3-dbus-fast`, `bleak`, `evtest`
- `/dev/uinput` is root-only (`crw------- root root`); user not in `input` group; sudo requires password
- Other input devices: Keychron V3 (wired USB), Logitech Unifying receiver — **no BLE HID devices**, so disabling BlueZ's `hogp` plugin costs nothing.

## Protocol research summary
- Remote is **BLE HID-over-GATT** but uses Apple vendor reports the kernel doesn't map. It is silent until userspace writes **`0xAF`** to the HID output report(s).
- Gen 1 (per Yanndroid, using bluepy handles): write `0xAF` → handle `0x001d`; enable notify on `0x0022` via CCCD `0x0024` = `01 00`; data on `0x0023` in 2/13/20/101-byte packets. Battery `0x0027`/`0x0028`; charge state `0x002a`/`0x002b` (`0xAB` charging, `0xAF` discharging, `0xBB` plugged). Handles may differ — discover via D-Bus.
- **Buttons** (byte 2 bitmask): `0x01` TV/"AirPlay", `0x02` Vol+, `0x04` Vol−, `0x08` Play/Pause, **`0x10` Siri**, `0x20` Menu, `0x80` touchpad click.
- **Touchpad:** 13 bytes (20 with two fingers); `x = d[6] + 255*(d[7] & 7)`; Y is low-res signed byte (~188..255, 0..38); pressure `d[11]`.
- **Mic:** while Siri held, 101-byte packets containing **Opus**. Yanndroid couldn't receive them because bluepy is stuck at 23-byte MTU — BlueZ D-Bus negotiates larger MTU, so should be fine.
- Gen 3 reference (azais): report `0xFA` mic, `0xFB` buttons, `0xFC` touch; Opus CELT-only WB, TOC `0xB8`, 20 ms @ 48 kHz mono, 99-byte payload, seq numbers + PLC. **Gen-1 audio framing is unconfirmed** — likely similar (101 ≈ 2-byte header + 99). This is the main unknown.
- **BlueZ `hogp` conflict:** hogp claims the HID service and denies the `0xAF` write (`org.bluez.Error.NotAuthorized`). Fix: `DisablePlugins=hogp` under `[General]` in `/etc/bluetooth/main.conf`, restart bluetooth, re-pair.

## Plan
### Phase 1 — Pair & probe
- `sudo apt install python3-evdev python3-dbus-fast evtest`
- Pair: hold **Menu + Vol+** ~5 s; `bluetoothctl` → scan on / pair / trust. MAC usually starts `48:A9:1C:` or `60:BE:C4:`. Keep any Apple TV off so it doesn't reclaim the remote.
- Try first with hogp enabled: write `0xAF` via `/dev/hidraw*` output report. If no data flows, disable hogp and use D-Bus `GattCharacteristic1` directly.
- Capture dumps (`btmon` + small script) of every button, touch gestures, and Siri-held audio. Pin down audio header bytes / TOC / sample rate; test-decode to WAV with libopus.

### Phase 2 — Minimum bar (Python daemon)
- BlueZ D-Bus (dbus-fast): enable write + notifications; **re-init on every reconnect** (remote sleeps aggressively).
- Siri down/up → uinput key down/up (key TBD).
- Opus → PCM via libopus (ctypes) → persistent PipeWire **virtual source** (loopback module: Audio/Sink capture side → Audio/Source playback side; feed with `pw-cat`). Silence when idle.
- Watch for ~100 ms lost at stream start.
- systemd service + udev rule for `/dev/uinput` access.

### Phase 3 — Touchpad mouse
- Absolute → relative deltas with smoothing/acceleration; extra scaling/filtering on low-res Y.
- Touchpad click → left click; right click via two-finger click or Play/Pause.

### Phase 4 — Presentation keys
- Vol+/− → Right/Left (or PageDown/PageUp).
- Recommended: **mode toggle** (e.g. long-press TV button, with desktop notification) so normal volume still works. Auto-detect of focused app on GNOME Wayland would need a Shell extension — later, if wanted.

### Implementation choice
Own small Python daemon (fast iteration during protocol discovery), borrowing protocol facts from the projects below. Fallback: add gen-1 support to azais-corentin's Rust client (already has a PipeWire mic source) if gen-1 frames match gen 3 closely.

## Open decisions
1. ~~Push-to-talk key~~ → F2 for now (may change; it's `ptt_key` in `config.toml`), consumer = Television electron app.
2. ~~Presentation mode~~ → always-on: Vol+ = `KEY_RIGHT`, Vol− = `KEY_LEFT` (no volume control from the remote).

## References
- https://github.com/Yanndroid/SiriRemote-Linux — gen 1, Python/bluepy, handles + button/touch format
- https://github.com/azais-corentin/siri-remote — gen 3, Rust, report IDs, Opus params, PipeWire source, hogp fix
- https://code.zanneth.com/zanneth/siriremote — gen 3, Rust, BlueZ D-Bus approach, hogp override, uinput
- https://github.com/Jack-R1/SiriRemoteVoiceDecoder — gen 1 Opus voice decoding on macOS (see jackr1.blogspot.com)

## Known risks / troubleshooting
- **Choppy or gappy audio (esp. after a reboot) → check the connection interval first.** Lossless audio needs ≤ ~15 ms; at the kernel default (30–50 ms, observed 45 ms) the remote drops ~38% of frames. The 7.5–15 ms range comes from `main.conf` `[LE]` defaults, but if the remote ever sends an LE connection parameter update request, BlueZ stores its preferred values per device (`/var/lib/bluetooth/<adapter>/<remote>/info`, `[ConnectionParameters]`, root-only) and loads them on every start, overriding the defaults. Not observed as of 2026-10-20.
  - Diagnose: `sudo btmon -w /tmp/x.btsnoop` during a reconnect, then `btmon -r /tmp/x.btsnoop | grep 'Connection interval'`; also `sudo cat` the info file above.
  - Fix: delete the `[ConnectionParameters]` section from that info file and restart bluetooth, or `bluetoothctl remove` + re-pair (Menu + Vol+ ~5 s). Re-pairing is what fixed it originally, because the kernel had kept the 30–50 ms params from the first pairing.
