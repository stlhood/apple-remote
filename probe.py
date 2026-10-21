#!/usr/bin/env python3
"""Phase 1 probe: wake the Siri Remote (A1962) with 0xAF and dump every notification.

Usage: python3 probe.py [seconds] [logfile]
"""
import asyncio
import sys
import time

from dbus_fast import BusType, Variant
from dbus_fast.aio import MessageBus

MAC = "48:A9:1C:79:EB:D7"
DEV = "/org/bluez/hci0/dev_" + MAC.replace(":", "_")
HID = DEV + "/service0015"
WAKE_CHAR = HID + "/char001c"  # value handle 0x001d
NOTIFY_CHARS = {
    HID + "/char0022": "hid0023",           # buttons / touch / audio
    DEV + "/service0026/char0027": "batt",  # battery level
    DEV + "/service0026/char002a": "chg",   # charge state
    DEV + "/service0032/char0039": "vend",  # Apple vendor service
}

t0 = time.monotonic()
log = None


def emit(line):
    line = f"{time.monotonic() - t0:9.3f} {line}"
    print(line, flush=True)
    if log:
        log.write(line + "\n")
        log.flush()


def handler(tag):
    def on_change(iface, changed, invalidated):
        if "Value" in changed:
            v = bytes(changed["Value"].value)
            emit(f"{tag} len={len(v):3d} {v.hex(' ')}")
    return on_change


async def proxy(bus, path):
    return bus.get_proxy_object("org.bluez", path, await bus.introspect("org.bluez", path))


async def main():
    global log
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 60
    if len(sys.argv) > 2:
        log = open(sys.argv[2], "w")

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()

    dev = (await proxy(bus, DEV)).get_interface("org.bluez.Device1")
    if not await dev.get_connected():
        emit("waiting for connection (press a button on the remote)...")
        try:
            await dev.call_connect()
        except Exception as e:  # e.g. "In Progress" when siri-remote.service is already connecting
            emit(f"connect: {e}; waiting")
            while not await dev.get_connected():
                await asyncio.sleep(0.1)
    while not await dev.get_services_resolved():
        await asyncio.sleep(0.1)
    emit("connected, services resolved")

    for path, tag in NOTIFY_CHARS.items():
        obj = await proxy(bus, path)
        char = obj.get_interface("org.bluez.GattCharacteristic1")

        obj.get_interface("org.freedesktop.DBus.Properties").on_properties_changed(handler(tag))
        try:
            await char.call_start_notify()
            emit(f"notify on {tag}")
        except Exception as e:
            emit(f"notify FAILED {tag}: {e}")

    wake = (await proxy(bus, WAKE_CHAR)).get_interface("org.bluez.GattCharacteristic1")
    try:
        await wake.call_write_value(b"\xaf", {"type": Variant("s", "request")})
        emit("wrote 0xAF to 0x001d")
    except Exception as e:
        emit(f"0xAF write FAILED: {e}")

    await asyncio.sleep(seconds)
    emit("done")


asyncio.run(main())
