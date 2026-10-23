# Siri Remote (A1962) on Linux

`siriremote.py` runs as `siri-remote.service` and turns the remote into:

| Remote | Does |
|---|---|
| Siri (hold) | holds **F2** (push-to-talk) and streams the mic to the PipeWire source **"Siri Remote"** |
| Vol+ | **Right arrow** (next slide) |
| Vol− | **Left arrow** (previous slide) |
| Touchpad, one finger | moves the mouse pointer |
| Touchpad click | left click (click and drag works) |
| Touchpad click with two fingers | right click |
| Touchpad, two fingers sliding | scroll |
| TV | **Alt+Tab** (switch to the previous application) |
| Menu | nothing; use it to wake the remote when it's asleep |
| Play/Pause | **F3**: the Television app's voice stop key (stops a voice request while the overlay shows Stop) |

Background, protocol notes and the phase plan are in [PLAN.md](PLAN.md).

## Files

- `siriremote.py`: the daemon
- `config.toml`: settings (keys, touchpad tuning, remote MAC)
- `deploy/`: installer, systemd unit, udev rule, PipeWire virtual-source config
- `probe.py`: dump the remote's notifications over D-Bus (`python3 probe.py [seconds] [logfile]`)
- `decode_test.py`: decode captured audio frames (hex, one per line) to a WAV
- `touch_analyze.py`: group a `probe.py` log into touch gestures and decode positions
- `captures/`: raw captures, git-ignored (voice recordings and btmon traces containing pairing keys)
  except `touch2.log`, the touch gesture capture used to replay-test `Touchpad`

## Changing keys

1. Edit `config.toml`:
   - `ptt_key`: key held while Siri is held (default `KEY_F2`)
   - `next_key`: key for Vol+ (default `KEY_RIGHT`)
   - `prev_key`: key for Vol− (default `KEY_LEFT`)
   - `tv_key`: key for TV (default `["KEY_LEFTALT", "KEY_TAB"]`, i.e. Alt+Tab)
   - `stop_key`: key for Play/Pause (default `KEY_F3`, the Television app's voice stop key, which is fixed
     in the app)

   Any of these can be a list for a key combo: the keys go down in order when the button is pressed and up
   in reverse when it's released.

   Names are Linux evdev key names, e.g. `KEY_F3`, `KEY_RIGHTALT`, `KEY_PAGEDOWN`. The full list is in
   `/usr/include/linux/input-event-codes.h`, or run
   `python3 -c "import evdev; print(sorted(k for k in evdev.ecodes.ecodes if k.startswith('KEY_')))"`.
2. Restart: `sudo systemctl restart siri-remote`
3. Check it took: `journalctl -u siri-remote -n 5` shows the keys on the first line. An unknown name makes the
   service exit with an error saying which setting is wrong.
4. If you changed `ptt_key`, set the same hotkey in the consuming app (the Television app: Settings → voice
   hotkey; `KEY_RIGHTALT` there is `AltRight`, `KEY_F3` is `F3`, etc.).

## Tuning the touchpad

In `config.toml`: `pointer_speed` (default 0.5), `scroll_speed` (default 0.5), `natural_scroll` (currently
`false`, wheel-style), `touch_deadzone` (default 30: how far a resting finger must move before the pointer
does, which keeps clicks and double-clicks from nudging the pointer), then `sudo systemctl restart siri-remote`. The touchpad shows up as a mouse called "Siri Remote
Touchpad", so GNOME Settings → Mouse speed applies as well.

## Using the mic

Pick **Siri Remote** as the input device in the app. Audio flows only while Siri is held; the source is
silent otherwise.

If PipeWire restarts while the Television app is running, the app falls back to "System default" and
doesn't list Siri Remote until the app is restarted, after which it reselects it by name. A reboot doesn't
trigger this, because PipeWire is up before the app starts.

## Operating

- Logs: `journalctl -u siri-remote -f`
- The remote sleeps when idle; any button press reconnects it. Use Menu to wake it: it's unmapped, so
  nothing happens if it was already awake. (A mapped button also wakes it, but that press may arrive late.)
- Menu + Vol+ held ~5 s puts the remote in pairing mode.
- Install / reinstall: `sudo deploy/install.sh` (udev rule, `uinput` group, hog override, systemd unit). The
  `main.conf` connection interval change is manual (see below). The virtual
  source config lives at `~/.config/pipewire/pipewire.conf.d/siri-remote-mic.conf` (copy of
  `deploy/siri-remote-mic.conf`).

## System changes this depends on

- `/etc/systemd/system/bluetooth.service.d/nohog.conf` (copy in `deploy/bluetooth-nohog.conf`, installed by
  `install.sh`): runs `bluetoothd -P hog` (BlueZ's HID plugin blocks the remote's wake-up write).
- `/etc/bluetooth/main.conf` `[LE]`: `MinConnectionInterval=6`, `MaxConnectionInterval=12` (otherwise
  ~38% of audio frames are dropped). Needs a re-pair to take effect for an already-paired remote.
- `/etc/udev/rules.d/60-siri-remote-uinput.rules` + `uinput` group: lets the service create the virtual keyboard.
