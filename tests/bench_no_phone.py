#!/usr/bin/env python3
"""Bench for CallAudio's service-made links with NO phone: throwaway call_rx /
call_tx sinks plus two fake "phone" streams (a pw-record acting as the SCO
sink, a pw-play acting as the SCO source) carrying the real SCO properties
and the pin. Drives the real CallAudio (pw-play/pw-record + four held pw-link
-m edges), checks links.check says ready, checks a tone each way, kills one
edge and checks that is detected, then removes everything.

Refuses to run if a call_rx or call_tx node already exists (an installed
setup is never touched), unless --use-installed-sinks: then it uses the
installed sinks instead of making its own, and refuses unless the service is
stopped and no call is up (it proves the edges attach to the real sinks).
Places no call; needs no phone.
Usage: tests/bench_no_phone.py [--use-installed-sinks]
"""
import array
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SPAREPHONE_RUNTIME", tempfile.mkdtemp(prefix="ap-bench-"))
from sparephone import _legacy_hook, backend_dbus as bd, links  # noqa: E402

FAKE_ADDR = "00:00:00:00:00:00"
procs = []


def run_bg(argv, **kw):
    p = subprocess.Popen(argv, preexec_fn=bd._die_with_parent, **kw)
    procs.append(p)
    return p


def tone(freq, secs=1.0, amp=12000):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * i / 16000))
                             for i in range(int(16000 * secs))]).tobytes()


def main():
    installed = "--use-installed-sinks" in sys.argv[1:]
    names = {((o.get("info") or {}).get("props") or {}).get("node.name") for o in links.dump()}
    if installed:
        # whichever unit name the box has: sparephone, or the earlier name's before `sparephone migrate`
        active = "active" if any(subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True,
                                                text=True).stdout.strip() == "active"
                                 for unit in ("sparephone", *filter(None, [_legacy_hook.get("OLD_SERVICE_BASE")]))) else ""
        calls = subprocess.run(["busctl", "--user", "call", "org.pipewire.Telephony", "/org/pipewire/Telephony/ag1",
                                "org.ofono.VoiceCallManager", "GetCalls"], capture_output=True, text=True)
        if active == "active" or calls.returncode != 0 or calls.stdout.split()[1:2] != ["0"]:
            print("refusing: --use-installed-sinks needs the service stopped and a readable, empty call list")
            return 2
        if not {"call_rx", "call_tx"} <= names:
            print("refusing: the installed call_rx/call_tx are not there")
            return 2
    elif names & {"call_rx", "call_tx"}:
        print("refusing: call_rx/call_tx already exist (installed setup?)")
        return 2
    if not installed:
        cli = run_bg(["pw-cli"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     text=True)
        for n in ("call_rx", "call_tx"):
            cli.stdin.write(f"create-node adapter {{ factory.name=support.null-audio-sink node.name={n} "
                            f"media.class=Audio/Sink/Internal audio.position=[MONO] }}\n")
        cli.stdin.flush()
        time.sleep(1.0)
    pin = ('api.bluez5.profile = "headset-audio-gateway" api.bluez5.address = "%s" '
           'node.autoconnect = false node.dont-fallback = true node.linger = true node.dont-move = true '
           'state.restore-target = false state.restore-props = false' % FAKE_ADDR)
    common = ["--raw", "--rate=16000", "--channels=1", "--format=s16"]
    out_path = Path(tempfile.mkdtemp()) / "uplink.raw"
    uplink = run_bg(["pw-record", *common, "-P", '{ node.name = "bluez_output.FAKE.1" factory.name = '
                     '"api.bluez5.sco.sink" target.object = "call_tx" stream.capture.sink = true %s }' % pin,
                     str(out_path)], stderr=subprocess.DEVNULL)
    far = run_bg(["pw-play", *common, "-P", '{ node.name = "bluez_input.FAKE.0" factory.name = '
                  '"api.bluez5.sco.source" target.object = "call_rx" %s }' % pin, "-"],
                 stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    a = bd.CallAudio()
    result = 1
    try:
        def rep():
            return links.check(own=a.own(), phone_address=FAKE_ADDR, pulse_defaults=None)

        def step():                                       # as the backend does: one read, checked, used
            objs = links.dump()
            return a.attach(links.check(objs, own=a.own(), phone_address=FAKE_ADDR, pulse_defaults=None), objs)
        r0 = rep()
        print("before:", {k: r0[k] for k in ("ok", "call_streams", "safe_unlinked", "ready", "unpinned", "problems")})
        t0 = time.monotonic()
        for _ in range(40):
            if step():
                break
            time.sleep(0.15)
        print(f"attached in {time.monotonic() - t0:.2f} s; ready={rep()['ready']}; edges={sorted(a.edges)}")
        far.stdin.write(tone(700, 1.5))                       # far side speaks
        far.stdin.flush()
        a.play_pcm(tone(1200, 1.5))                           # agent speaks
        time.sleep(0.5)
        print(f"far side reached our recorder: rx peak {a.rx_peak} of 12000")

        # The phone reopens its audio link: the uplink stream goes away and a new
        # one (new node ids) appears. Does the old pw-link -m exit? Is it re-made?
        old_edge = a.edges["uplink"]
        uplink.terminate()
        uplink.wait(2)
        time.sleep(0.5)
        print("reopen: old uplink edge process exited when its port vanished:", old_edge.poll() is not None)
        uplink2 = run_bg(["pw-record", *common, "-P", '{ node.name = "bluez_output.FAKE.1" factory.name = '
                          '"api.bluez5.sco.sink" target.object = "call_tx" stream.capture.sink = true %s }' % pin,
                          str(out_path)], stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        if old_edge.poll() is not None:
            print("reopen: alive() after the old edge exited:", a.alive(), "(False = the service fails the call closed)")
        else:
            t1 = time.monotonic()
            back = False
            for _ in range(40):
                try:
                    if step():
                        back = True
                        break
                except RuntimeError as e:
                    print("reopen: attach raised:", e)
                    break
                time.sleep(0.15)
            print(f"reopen: relinks={a.relinks}; ready again: {back} in {time.monotonic() - t1:.2f} s")
            if back:
                a.play_pcm(tone(1200, 1.0))                   # agent speaks on the re-made edge
                time.sleep(0.3)
            if not back:
                r = rep()
                print("reopen: last report:", {k: r.get(k) for k in ("ok", "violation", "call_streams", "ready",
                      "uplink_linked", "far_linked", "player_linked", "recorder_linked", "problems", "unpinned",
                      "unrecognized", "bad_links")}, "| ports:", a.ports_unresolved)
        del uplink2
        next(iter(a.edges.values())).terminate()              # an edge dies
        time.sleep(0.3)
        print("edge death detected (alive() is False):", not a.alive())
        try:
            step()
            print("attach after edge death: did NOT raise (bad)")
        except RuntimeError:
            print("attach after edge death: raised (fail closed)")
        result = 0
    finally:
        a.stop()
        time.sleep(0.3)
        objs = links.dump()
        bench = {o["id"] for o in objs if str(o.get("type")).endswith(":Node") and ((o.get("info") or {}).get(
            "props") or {}).get("node.name") in ("call_rx", "call_tx", "sparephone-tx", "sparephone-rx",
                                                 "bluez_output.FAKE.1", "bluez_input.FAKE.0")}
        print("links left touching the bench nodes after stop():", sum(
            1 for o in objs if str(o.get("type")).endswith(":Link") and (
                (o.get("info") or {}).get("output-node-id") in bench or (o.get("info") or {}).get("input-node-id") in bench)))
        for p in reversed(procs):
            p.terminate()
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()
        time.sleep(0.5)
        if out_path.exists():
            b = out_path.read_bytes()
            s = array.array("h"); s.frombytes(b[: len(b) // 2 * 2])
            print(f"agent voice reached the fake phone uplink: peak {max((abs(x) for x in s), default=0)} of 12000")
            out_path.unlink()
        left = {((o.get("info") or {}).get("props") or {}).get("node.name") for o in links.dump()} & (
            {"sparephone-tx", "sparephone-rx", "bluez_output.FAKE.1", "bluez_input.FAKE.0"}
            | (set() if installed else {"call_rx", "call_tx"}))
        print("bench nodes left:", sorted(left) or "none")
    return result


if __name__ == "__main__":
    sys.exit(main())
