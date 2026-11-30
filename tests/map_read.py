#!/usr/bin/env python3
"""List recent messages on the phone over Bluetooth MAP.

Usage: map_read.py [count]   (default 3 per folder)
Needs: bluez-obex (obex.service), and on the iPhone:
Settings > Bluetooth > (i) your laptop's name > Show Notifications.
"""
import sys
import dbus
from bluez_lookup import open_map

count = int(sys.argv[1]) if len(sys.argv) > 1 else 3
cli, sp, mas = open_map(dbus.SessionBus())
try:
    print("folders:", [str(f.get("Name")) for f in mas.ListFolders({})])
    for folder in ("inbox", "sent", "outbox"):
        msgs = mas.ListMessages(folder, {"MaxCount": dbus.UInt16(count)})
        print(f"{folder}: {len(msgs)}")
        for p in msgs.values():
            print("  ", str(p.get("Type")), str(p.get("Timestamp")),
                  "from:", str(p.get("SenderName") or p.get("Sender")),
                  "| read:", bool(p.get("Read")),
                  "|", str(p.get("Subject", "")))
finally:
    cli.RemoveSession(sp)
