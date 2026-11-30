#!/usr/bin/env python3
"""Send one SMS from the phone over Bluetooth MAP.

Usage: map_send.py <number-E164> <text>
The phone accepts the message and empties its outbox, but iOS does not record
it in the MAP "sent" folder, so delivery cannot be confirmed from here.
"""
import os
import sys
import tempfile
import dbus
import dbus.mainloop.glib
from gi.repository import GLib
from bluez_lookup import open_map

if len(sys.argv) != 3:
    raise SystemExit(__doc__)
number, text = sys.argv[1], sys.argv[2]

body = "BEGIN:MSG\r\n" + text + "\r\nEND:MSG\r\n"
bmsg = ("BEGIN:BMSG\r\nVERSION:1.0\r\nSTATUS:UNREAD\r\nTYPE:SMS_GSM\r\n"
        "FOLDER:telecom/msg/outbox\r\n"
        "BEGIN:VCARD\r\nVERSION:2.1\r\nN:\r\nTEL:\r\nEND:VCARD\r\n"
        "BEGIN:BENV\r\nBEGIN:VCARD\r\nVERSION:2.1\r\nN:\r\nTEL:" + number + "\r\nEND:VCARD\r\n"
        "BEGIN:BBODY\r\nCHARSET:UTF-8\r\nLENGTH:" + str(len(body.encode())) + "\r\n" + body +
        "END:BBODY\r\nEND:BENV\r\nEND:BMSG\r\n")

fd, path = tempfile.mkstemp(suffix=".bmsg")
with os.fdopen(fd, "w", newline="") as f:
    f.write(bmsg)

dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
bus = dbus.SessionBus()
loop = GLib.MainLoop()
status = {"value": "timeout"}


def changed(iface, props, invalidated, path=None):
    if props.get("Status") in ("complete", "error"):
        status["value"] = str(props["Status"])
        loop.quit()


bus.add_signal_receiver(changed, "PropertiesChanged", "org.freedesktop.DBus.Properties",
                        path_keyword="path")
cli, sp, mas = open_map(bus)
try:
    mas.PushMessage(path, "outbox", {"Transparent": False, "Retry": True, "Charset": "utf8"})
    GLib.timeout_add_seconds(30, loop.quit)
    loop.run()
    print("transfer:", status["value"])
finally:
    os.unlink(path)
    cli.RemoveSession(sp)
sys.exit(0 if status["value"] == "complete" else 1)
