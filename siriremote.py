#!/usr/bin/env python3
"""Siri Remote (A1962, gen 1) daemon.

- Siri button held  -> a configurable key held via uinput (push-to-talk).
- Vol+ / Vol-       -> presentation next / previous keys (default Right / Left).
- TV               -> Alt+Tab (switch to the previous application).
- Play/Pause       -> F3 (the Television app's voice stop key).
- Touchpad          -> mouse: one finger moves, click = left, two-finger click =
                       right, two-finger slide scrolls.
- Mic audio         -> PipeWire virtual source "siri_remote_mic".

Control (connect, wake with 0xAF, enable notifications) goes through BlueZ
D-Bus. Data is read from the HCI monitor socket instead, because bluetoothd
truncates notifications to the remote's 23-byte ATT MTU while the remote sends
101-byte audio frames regardless. The monitor socket needs CAP_NET_RAW.

Usage: siriremote.py [config.toml]
"""
import asyncio
import ctypes
import itertools
import logging
import math
import os
import socket
import struct
import sys
import time
import tomllib

import evdev
from dbus_fast import BusType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.errors import DBusError

log = logging.getLogger("siriremote")

DEFAULTS = {
    "mac": "48:A9:1C:79:EB:D7",
    "adapter": "hci0",
    "ptt_key": "KEY_F2",
    "next_key": "KEY_RIGHT",
    "prev_key": "KEY_LEFT",
    "tv_key": ["KEY_LEFTALT", "KEY_TAB"],
    "stop_key": "KEY_F3",
    "pipewire_source": "siri_remote_mic",
    "pointer_speed": 0.5,     # pointer counts per touchpad unit (pad is ~1700 units wide)
    "scroll_speed": 0.5,      # hi-res wheel units (120 = one notch) per touchpad unit
    "natural_scroll": True,   # content follows the fingers, like a laptop touchpad
    "touch_deadzone": 30,     # touchpad units a resting finger must move before the pointer does
}

# GATT handles on the A1962 (see PLAN.md, Findings).
HID_SERVICE = "service0015"
WAKE_CHAR = "char001c"    # value handle 0x001d
DATA_CHAR = "char0022"    # value handle 0x0023
DATA_HANDLE = 0x0023

BTN_TV = 0x01
BTN_VOL_UP = 0x02
BTN_VOL_DOWN = 0x04
BTN_PLAY = 0x08
BTN_SIRI = 0x10
AUDIO_TAG = 0x10          # first byte of an audio notification
AUDIO_IDLE = 0.3          # seconds without frames before the stream is closed

RATE = 48000
FRAME_SAMPLES = 960       # 20 ms
MAX_PLC_FRAMES = 10       # conceal at most this many missing frames per gap

BTN_CLICK = 0x80          # touchpad pressed (button byte of touch packets)
TOUCH_SMOOTHING = 0.5     # weight of the newest position sample
CLICK_SETTLE = 0.15       # seconds of pointer motion ignored around a click edge
TOUCH_GAP = 0.1           # seconds between packets that end a touch
STILL_SPEED = 1.5         # touchpad units per packet below which the finger counts as resting
STILL_TIME = 0.12         # seconds of resting that re-arm the deadzone


# --- HCI monitor -------------------------------------------------------------

HCI_CHANNEL_MONITOR = 2
HCI_DEV_NONE = 0xFFFF
MON_ACL_RX = 5
L2CAP_CID_ATT = 0x0004
ATT_HANDLE_VALUE_NTF = 0x1B


def open_monitor():
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    # Python's bind() can't express an HCI channel, so bind sockaddr_hci directly.
    addr = struct.pack("<HHH", socket.AF_BLUETOOTH, HCI_DEV_NONE, HCI_CHANNEL_MONITOR)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.bind(sock.fileno(), addr, len(addr)) < 0:
        err = ctypes.get_errno()
        sock.close()
        raise OSError(err, f"bind HCI monitor: {os.strerror(err)} (needs CAP_NET_RAW)")
    sock.setblocking(False)
    return sock


class AttReassembler:
    """Turns monitor ACL RX packets into (index, att_handle, value) notifications."""

    def __init__(self):
        self.partial = {}  # (index, conn) -> bytearray

    def feed(self, index, acl):
        if len(acl) < 4:
            return None
        hdr, _ = struct.unpack_from("<HH", acl)
        conn, pb = hdr & 0x0FFF, (hdr >> 12) & 0x3
        data = acl[4:]
        key = (index, conn)
        if pb == 0x1:  # continuation fragment
            buf = self.partial.get(key)
            if buf is None:
                return None
            buf += data
        else:
            buf = self.partial[key] = bytearray(data)
        if len(buf) < 4:
            return None
        l2len, cid = struct.unpack_from("<HH", buf)
        if len(buf) < 4 + l2len:
            return None
        del self.partial[key]
        att = bytes(buf[4:4 + l2len])
        if cid != L2CAP_CID_ATT or len(att) < 3 or att[0] != ATT_HANDLE_VALUE_NTF:
            return None
        return index, struct.unpack_from("<H", att, 1)[0], att[3:]


def parse_monitor(packet, reassembler):
    if len(packet) < 6:
        return None
    opcode, index, length = struct.unpack_from("<HHH", packet)
    if opcode != MON_ACL_RX:
        return None
    return reassembler.feed(index, packet[6:6 + length])


# --- Opus --------------------------------------------------------------------

class OpusDecoder:
    def __init__(self):
        self.lib = ctypes.CDLL("libopus.so.0")
        self.lib.opus_decoder_create.restype = ctypes.c_void_p
        self.lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
        self.lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                         ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
        self.pcm = (ctypes.c_int16 * FRAME_SAMPLES)()
        self.dec = None
        self.reset()

    def reset(self):
        if self.dec:
            self.lib.opus_decoder_destroy(self.dec)
        err = ctypes.c_int()
        self.dec = self.lib.opus_decoder_create(RATE, 1, ctypes.byref(err))
        if err.value != 0:
            raise RuntimeError(f"opus_decoder_create failed: {err.value}")

    def decode(self, frame):
        """Decode one frame; None conceals a lost frame."""
        n = self.lib.opus_decode(self.dec, frame, len(frame) if frame else 0,
                                 self.pcm, FRAME_SAMPLES, 0)
        if n < 0:
            log.warning("opus_decode error %d", n)
            return bytes(FRAME_SAMPLES * 2)
        return bytes(self.pcm)[: n * 2]


# --- PipeWire ----------------------------------------------------------------

class AudioStream:
    """One pw-cat per utterance, linked by hand into the virtual source.

    WirePlumber won't route a playback stream into an Audio/Source/Virtual
    node, so pw-cat starts unlinked and we pw-link it ourselves.
    """

    def __init__(self, source, on_idle):
        self.source = source
        self.on_idle = on_idle
        self.decoder = OpusDecoder()
        self.proc = None
        self.next_seq = None
        self.idle = None
        self.ids = itertools.count()

    async def frame(self, seq, opus):
        if self.proc is None:
            await self._start()
        if self.next_seq is not None:
            missing = (seq - self.next_seq) & 0xFFFF
            if missing:
                log.debug("lost %d audio frame(s) before seq %d", missing, seq)
            for _ in range(min(missing, MAX_PLC_FRAMES)):
                self._write(self.decoder.decode(None))
        self.next_seq = (seq + 1) & 0xFFFF
        self._write(self.decoder.decode(opus))
        if self.idle:
            self.idle.cancel()
        self.idle = asyncio.get_running_loop().call_later(
            AUDIO_IDLE, lambda: asyncio.ensure_future(self._idle()))

    async def _idle(self):
        self.idle = None
        await self.stop()
        self.on_idle()

    def _write(self, pcm):
        try:
            self.proc.stdin.write(pcm)
        except (BrokenPipeError, ConnectionResetError):
            log.warning("pw-cat went away")

    async def _start(self):
        self.decoder.reset()
        self.next_seq = None
        name = f"siri_remote_feed_{next(self.ids)}"
        self.proc = await asyncio.create_subprocess_exec(
            "pw-cat", "--playback", "--raw", "--format", "s16", "--rate", str(RATE),
            "--channels", "1", "--latency", "20ms",
            "-P", f"{{ node.autoconnect=false node.name={name} }}", "-",
            stdin=asyncio.subprocess.PIPE)
        asyncio.ensure_future(self._link(name))
        log.info("audio stream started")

    async def _link(self, name):
        for _ in range(40):
            link = await asyncio.create_subprocess_exec(
                "pw-link", f"{name}:output_MONO", f"{self.source}:input_MONO",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            if await link.wait() == 0:
                return
            await asyncio.sleep(0.025)
        log.error("could not link %s to %s (is the virtual source installed?)", name, self.source)

    async def stop(self):
        if self.idle:
            self.idle.cancel()
            self.idle = None
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), 2)
        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
            proc.kill()
        log.info("audio stream stopped")


# --- Touchpad ----------------------------------------------------------------

def s12(v):
    return v - 0x1000 if v & 0x800 else v


class Touchpad:
    """Turns touch packets into a relative mouse.

    Packet: [fingers] [buttons] 32 [time u16] then per finger [state] [x:12 y:12]
    [3 pressure/size bytes] ... X grows rightwards, Y grows towards the top.
    The pressure bytes drop to zero when the finger lifts; the state byte's
    bits aren't a reliable contact flag.

    Pressing the pad rolls the fingertip, so a deadzone is armed on contact,
    at every click edge and whenever the finger rests; the pointer stays put
    until the finger leaves it.
    """

    def __init__(self, cfg):
        e = evdev.ecodes
        self.ui = evdev.UInput({
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT],
            e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_WHEEL_HI_RES],
        }, name="Siri Remote Touchpad")
        self.speed = cfg["pointer_speed"]
        self.deadzone = cfg["touch_deadzone"]
        self.anchor = None     # deadzone centre, None while moving freely
        self.still_since = None
        self.scroll_speed = cfg["scroll_speed"] * (1 if cfg["natural_scroll"] else -1)
        self.pos = None        # smoothed position of the first finger
        self.fingers = 0
        self.button = None     # mouse button currently held
        self.settle_until = 0.0
        self.last = 0.0        # time of the previous touch packet
        self.rem_x = self.rem_y = self.rem_wheel = 0.0
        self.wheel_hi_res = 0  # hi-res units not yet sent as a whole notch

    def packet(self, d):
        e = evdev.ecodes
        now = time.monotonic()
        fingers = d[0]
        clicked = bool(d[1] & BTN_CLICK)
        if clicked and self.button is None:
            self.button = e.BTN_RIGHT if fingers >= 2 else e.BTN_LEFT
            self._key(self.button, 1)
            self.settle_until = now + CLICK_SETTLE
            self.anchor = self.pos
        elif not clicked and self.button is not None:
            self._key(self.button, 0)
            self.button = None
            self.settle_until = now + CLICK_SETTLE
            self.anchor = self.pos

        touching = any(d[9:12])
        if not touching or fingers != self.fingers or now - self.last > TOUCH_GAP:
            self.pos = None
            self.fingers = fingers
        self.last = now
        if not touching:
            return
        x, y = s12(d[6] | (d[7] & 0x0F) << 8), s12(d[7] >> 4 | d[8] << 4)
        if self.pos is None:
            self.pos = self.anchor = (x, y)
            self.still_since = None
            return
        px, py = self.pos
        sx, sy = px + TOUCH_SMOOTHING * (x - px), py + TOUCH_SMOOTHING * (y - py)
        self.pos = (sx, sy)
        dx, dy = sx - px, py - sy  # screen Y grows downwards
        if math.hypot(dx, dy) < STILL_SPEED:
            if self.still_since is None:
                self.still_since = now
            elif self.anchor is None and now - self.still_since > STILL_TIME:
                self.anchor = self.pos
        else:
            self.still_since = None
        if self.anchor is not None:
            if math.hypot(sx - self.anchor[0], sy - self.anchor[1]) < self.deadzone:
                return
            self.anchor = None
        if now < self.settle_until:
            return
        if fingers >= 2:
            self._scroll(dy)
        else:
            self._move(dx, dy)

    def _move(self, dx, dy):
        e = evdev.ecodes
        self.rem_x += dx * self.speed
        self.rem_y += dy * self.speed
        ix, iy = int(self.rem_x), int(self.rem_y)
        if not (ix or iy):
            return
        self.rem_x -= ix
        self.rem_y -= iy
        if ix:
            self.ui.write(e.EV_REL, e.REL_X, ix)
        if iy:
            self.ui.write(e.EV_REL, e.REL_Y, iy)
        self.ui.syn()

    def _scroll(self, dy):
        e = evdev.ecodes
        # Fingers moving down = dy > 0; natural scrolling then scrolls up (wheel > 0).
        self.rem_wheel += dy * self.scroll_speed
        hi = int(self.rem_wheel)
        if not hi:
            return
        self.rem_wheel -= hi
        self.ui.write(e.EV_REL, e.REL_WHEEL_HI_RES, hi)
        self.wheel_hi_res += hi
        notches = int(self.wheel_hi_res / 120)
        if notches:
            self.wheel_hi_res -= notches * 120
            self.ui.write(e.EV_REL, e.REL_WHEEL, notches)
        self.ui.syn()

    def _key(self, code, value):
        self.ui.write(evdev.ecodes.EV_KEY, code, value)
        self.ui.syn()

    def release(self):
        if self.button is not None:
            self._key(self.button, 0)
            self.button = None
        self.pos = None


# --- Remote ------------------------------------------------------------------

class Remote:
    def __init__(self, cfg):
        self.cfg = cfg
        self.index = int(cfg["adapter"].removeprefix("hci"))
        self.dev_path = f"/org/bluez/{cfg['adapter']}/dev_" + cfg["mac"].replace(":", "_")
        codes = evdev.ecodes.ecodes
        # Each button holds a chord: keys pressed in order, released in reverse.
        self.keys = {
            BTN_SIRI: [codes[k] for k in cfg["ptt_key"]],
            BTN_VOL_UP: [codes[k] for k in cfg["next_key"]],
            BTN_VOL_DOWN: [codes[k] for k in cfg["prev_key"]],
            BTN_TV: [codes[k] for k in cfg["tv_key"]],
            BTN_PLAY: [codes[k] for k in cfg["stop_key"]],
        }
        self.ui = evdev.UInput({evdev.ecodes.EV_KEY: list({k for ks in self.keys.values() for k in ks})},
                               name="Siri Remote")
        # The remote only sends audio while Siri is held, so audio stopping is a
        # backstop for a lost release packet.
        self.audio = AudioStream(cfg["pipewire_source"], lambda: self.set_button(BTN_SIRI, False))
        self.held = 0  # buttons whose keys are currently down
        self.touchpad = Touchpad(cfg)
        self.resolved = asyncio.Event()
        self.disconnected = asyncio.Event()

    def set_button(self, button, down):
        if down == bool(self.held & button):
            return
        self.held ^= button
        keys = self.keys[button]
        for key in keys if down else reversed(keys):
            self.ui.write(evdev.ecodes.EV_KEY, key, 1 if down else 0)
            self.ui.syn()
        log.info("%s %s", "+".join(evdev.ecodes.KEY[k] for k in keys), "down" if down else "up")

    def release_all(self):
        for button in self.keys:
            self.set_button(button, False)
        self.touchpad.release()

    async def notification(self, value):
        if len(value) == 2:
            for button in self.keys:
                self.set_button(button, bool(value[1] & button))
        elif len(value) >= 13 and value[0] in (1, 2):
            self.touchpad.packet(value)
        elif len(value) >= 7 and value[0] == AUDIO_TAG:
            # Audio frames carry the button byte too; use it to catch a Siri
            # press whose button packet was lost during reconnect.
            if value[1] & BTN_SIRI:
                self.set_button(BTN_SIRI, True)
            seq, n = struct.unpack_from("<H", value, 4)[0], value[6]
            await self.audio.frame(seq, value[7:7 + n])

    # BlueZ control

    async def run_bluez(self):
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        while True:
            try:
                await self._session(bus)
            except DBusError as e:
                log.info("bluez: %s", e)
            except Exception:
                log.exception("bluez session failed")
            self.release_all()
            await self.audio.stop()
            await asyncio.sleep(1)

    async def _proxy(self, bus, path):
        return bus.get_proxy_object("org.bluez", path, await bus.introspect("org.bluez", path))

    async def _session(self, bus):
        obj = await self._proxy(bus, self.dev_path)
        dev = obj.get_interface("org.bluez.Device1")
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        self.resolved.clear()
        self.disconnected.clear()

        def changed(iface, changed, invalidated):
            if "ServicesResolved" in changed and changed["ServicesResolved"].value:
                self.resolved.set()
            if "Connected" in changed and not changed["Connected"].value:
                self.disconnected.set()

        props.on_properties_changed(changed)
        try:
            if not await dev.get_connected():
                # With the hog plugin disabled nothing auto-connects the remote,
                # so keep a connection attempt pending; it completes as soon as
                # a button press makes the remote advertise.
                await dev.call_connect()
            if await dev.get_services_resolved():
                self.resolved.set()
            await self.resolved.wait()
            await self._wake(bus)
            log.info("remote connected and awake")
            await self.disconnected.wait()
            log.info("remote disconnected")
        finally:
            props.off_properties_changed(changed)

    async def _wake(self, bus):
        hid = f"{self.dev_path}/{HID_SERVICE}"
        data = (await self._proxy(bus, f"{hid}/{DATA_CHAR}")).get_interface("org.bluez.GattCharacteristic1")
        try:
            await data.call_start_notify()
        except DBusError as e:
            log.debug("StartNotify: %s", e)  # already notifying from an earlier session
        wake = (await self._proxy(bus, f"{hid}/{WAKE_CHAR}")).get_interface("org.bluez.GattCharacteristic1")
        await wake.call_write_value(b"\xaf", {"type": Variant("s", "request")})

    # HCI monitor

    async def run_monitor(self):
        sock = open_monitor()
        reassembler = AttReassembler()
        loop = asyncio.get_running_loop()
        while True:
            packet = await loop.sock_recv(sock, 4096)
            ntf = parse_monitor(packet, reassembler)
            # Assumes no other connected device notifies on handle 0x0023.
            if ntf and ntf[0] == self.index and ntf[1] == DATA_HANDLE:
                await self.notification(ntf[2])


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            cfg.update(tomllib.load(f))
    for name in ("ptt_key", "next_key", "prev_key", "tv_key", "stop_key"):
        if isinstance(cfg[name], str):
            cfg[name] = [cfg[name]]
        for key in cfg[name]:
            if key not in evdev.ecodes.ecodes:
                raise SystemExit(f"unknown {name} {key!r} (use an evdev name like KEY_F2)")
    return cfg


async def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(message)s")
    default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.toml")
    cfg = load_config(sys.argv[1] if len(sys.argv) > 1 else default)
    log.info("ptt_key=%s next_key=%s prev_key=%s tv_key=%s stop_key=%s mac=%s source=%s",
             *("+".join(cfg[k]) for k in ("ptt_key", "next_key", "prev_key", "tv_key", "stop_key")),
             cfg["mac"], cfg["pipewire_source"])
    remote = Remote(cfg)
    try:
        await asyncio.gather(remote.run_monitor(), remote.run_bluez())
    finally:
        remote.release_all()


if __name__ == "__main__":
    asyncio.run(main())
