"""Shared helper: find the paired Bluetooth phone by its configured name (policy.phone_name) via BlueZ."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sparephone import policy  # noqa: E402

# Work from ssh sessions too, where the user-session env may be missing.
os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={os.environ['XDG_RUNTIME_DIR']}/bus")

import dbus

NAME = policy.phone_name()


def find_address(name=NAME):
    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    paired = [ifs["org.bluez.Device1"] for ifs in om.GetManagedObjects().values()
              if "org.bluez.Device1" in ifs
              and str(ifs["org.bluez.Device1"].get("Name", "")) == name
              and bool(ifs["org.bluez.Device1"].get("Paired", False))]
    connected = [d for d in paired if bool(d.get("Connected", False))]
    for group in (connected, paired):          # paired on several controllers: use the connected one
        if len(group) == 1:
            return str(group[0]["Address"])
    raise SystemExit(f"cannot pick {name}: {len(paired)} paired, {len(connected)} connected")


def open_map(session_bus):
    """Open a MAP session; it lives only as long as this process holds the bus."""
    cli = dbus.Interface(session_bus.get_object("org.bluez.obex", "/org/bluez/obex"),
                         "org.bluez.obex.Client1")
    sp = cli.CreateSession(find_address(), {"Target": "map"})
    mas = dbus.Interface(session_bus.get_object("org.bluez.obex", sp),
                         "org.bluez.obex.MessageAccess1")
    mas.SetFolder("telecom/msg")
    return cli, sp, mas
