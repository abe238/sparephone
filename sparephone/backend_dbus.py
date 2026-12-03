"""Live backend: org.pipewire.Telephony for calls, org.bluez.obex MAP for texts,
pw-play/pw-record plus held pw-link edges for call audio (see CallAudio).

dbus-python is not thread-safe, so every D-Bus call runs on one GLib loop
thread; other threads marshal through run(). Numbers are passed over D-Bus
only (never in a process argv) and never logged.
"""
import ctypes
import json
import logging
import os
import re
import queue
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

from . import paths
from . import links
from .policy import phone_name
from .server import bind_private_unix, peer_uid
from .voicemail import FarTap, greeting_whole, spoken_len, voiced_s

log = logging.getLogger("sparephone")

TEL = "org.pipewire.Telephony"
TEL_ROOT = "/org/pipewire/Telephony"
AG_IFACE = "org.pipewire.Telephony.AudioGateway1"
OBEX = "org.bluez.obex"
RATE, CHANNELS, FORMAT = 16000, 1, "s16le"
FRAME_BYTES = 640           # 20 ms of 16 kHz s16le mono


class LoopThread:
    def __init__(self):
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.loop = GLib.MainLoop()
        self.thread = threading.Thread(target=self.loop.run, daemon=True, name="glib")
        self.thread.start()

    def run(self, fn, *args, timeout=10.0):
        if threading.current_thread() is self.thread:
            return fn(*args)
        box, done, cancelled = {}, threading.Event(), threading.Event()

        def call():
            if cancelled.is_set():
                return False       # the caller gave up before this started: never run it late
            try:
                box["value"] = fn(*args)
            except Exception as e:  # handed back to the caller's thread
                box["error"] = e
            done.set()
            return False

        GLib.idle_add(call)
        if not done.wait(timeout):
            cancelled.set()        # a call already running cannot be stopped; it has its own D-Bus timeout
            raise TimeoutError("D-Bus call timed out")
        if "error" in box:
            raise box["error"]
        return box.get("value")


class DBusBackend:
    def __init__(self):
        self.lt = LoopThread()
        self.session = self.lt.run(dbus.SessionBus)
        self.system = self.lt.run(dbus.SystemBus)
        self.ag = None
        self.map = None                  # (client iface, session path, MessageAccess1)
        self.msg_paths = {}              # message id -> object path
        self.transfers = {}              # transfer path -> last Status
        self.tlock = threading.Lock()
        self.map_lock = threading.RLock()
        self.lt.run(self._watch_transfers)

    # ---------- helpers on the loop thread ----------

    def _watch_transfers(self):
        def changed(iface, props, _inv, path=None):
            if iface == "org.bluez.obex.Transfer1" and "Status" in props:
                with self.tlock:
                    self.transfers[str(path)] = str(props["Status"])
        self.session.add_signal_receiver(changed, "PropertiesChanged",
                                         "org.freedesktop.DBus.Properties", path_keyword="path")

    def _find_ag(self):
        """The phone's audio gateway, matched by Bluetooth address. Another
        phone connected hands-free has a gateway here too, and the first one
        listed can be that phone's (review 2026-11-28, linux-audio G). Without
        exactly one gateway carrying the phone's address this raises, so
        nothing is read from, or sent to, any phone."""
        return gateway_for(self.session, self.phone_address())

    def _vcm(self):
        # Looked up by address on every use, never remembered: a gateway path
        # can come back as another phone's after a reconnect.
        self.ag = self._find_ag()
        return dbus.Interface(self.session.get_object(TEL, self.ag), "org.ofono.VoiceCallManager")

    def close(self):
        """Stop the GLib loop thread (the daemon's last step before exiting)."""
        self.lt.loop.quit()
        self.lt.thread.join(5)

    # ---------- link ----------

    def link_status(self):
        def probe():
            out = {"telephony": False, "obex": False, "map_session": self.map is not None}
            try:
                self.ag = self._find_ag()
                out["telephony"] = True
            except Exception:
                self.ag = None
            out["obex"] = bool(self.session.name_has_owner(OBEX))
            return out
        out = self.lt.run(probe)
        try:
            r = subprocess.run(["pactl", "list", "cards", "short"], capture_output=True,
                               text=True, timeout=3)
            cards = r.stdout if r.returncode == 0 else None
        except Exception:
            cards = None
        # the phone's own card, by address (review of e43576f: "any bluez_card"
        # let the owner's speakers hide a missing phone card); None = unknown.
        addr = self.phone_address()
        out["card"] = links.phone_card_present(cards, addr)
        out["other_bt_cards"] = links.other_bluetooth_cards(cards, addr)   # a count, for the watch's log
        return out

    # ---------- calls ----------

    def get_calls(self):
        def calls():
            try:
                res = self._vcm().GetCalls(timeout=2)
            except dbus.DBusException:
                self.ag = None
                raise
            return [{"path": str(p), "state": str(props.get("State", "")),
                     "number": str(props.get("LineIdentification", "") or "")} for p, props in res.items()]
        try:
            return self.lt.run(calls, timeout=3)
        except (dbus.DBusException, TimeoutError, RuntimeError) as e:
            from .service import CallsUnavailable
            raise CallsUnavailable(type(e).__name__) from None

    @staticmethod
    def _timeouts_as_timeout(fn):
        """A D-Bus timeout (NoReply, Timeout, TimedOut) means the request may still
        land on the phone: report it as TimeoutError (unknown), never as refused."""
        try:
            return fn()
        except dbus.DBusException as e:
            if e.get_dbus_name() in ("org.freedesktop.DBus.Error.NoReply", "org.freedesktop.DBus.Error.Timeout",
                                     "org.freedesktop.DBus.Error.TimedOut"):
                raise TimeoutError(e.get_dbus_name()) from None
            raise

    def dial(self, number):
        self.lt.run(lambda: self._timeouts_as_timeout(lambda: self._vcm().Dial(number, timeout=6)), timeout=8)

    def _call(self, path):
        """A call object, only if it is under the phone's gateway as
        matched right now. A failure here is before anything was sent."""
        if not str(path).startswith(self._find_ag() + "/"):
            raise RuntimeError("the call is not on the phone's gateway")
        return dbus.Interface(self.session.get_object(TEL, path, introspect=False), "org.ofono.VoiceCall")

    def answer(self, path):
        def answer():
            call = self._call(path)
            self._timeouts_as_timeout(lambda: call.Answer(timeout=4))
        self.lt.run(answer, timeout=5)

    def answer_given_up(self, path):
        """The service released a call whose Answer was accepted. Nothing to do here: this backend keeps no
        claim, and the audio_stop that follows takes our audio off the call."""

    def hangup(self, path):
        # Hanging up is the one request that must not need a single gateway: when
        # the phone shows up on two gateways at once (a second controller),
        # every other request is refused, and a call of ours would otherwise stay
        # up with its audio open. The path must still sit under a gateway that
        # carries the phone's address, as matched right now.
        def hang_up():
            under = [g for g in gateways_for(self.session, self.phone_address()) if str(path).startswith(g + "/")]
            if not under:
                raise RuntimeError("the call is not on the phone's gateway")
            dbus.Interface(self.session.get_object(TEL, path, introspect=False),
                           "org.ofono.VoiceCall").Hangup(timeout=4)
        self.lt.run(hang_up, timeout=5)

    def hangup_all(self):
        self.lt.run(lambda: self._vcm().HangupAll(timeout=4), timeout=5)

    def send_tone(self, digit):
        # A timeout of SendTones means the tone may still be played: TimeoutError
        # (unknown), like dial. Finding the gateway comes first and outside that
        # rule: if it times out, nothing was sent, and the error says so.
        def send():
            vcm = self._vcm()
            return self._timeouts_as_timeout(lambda: vcm.SendTones(digit, timeout=4))
        self.lt.run(send, timeout=5)

    # ---------- audio ----------

    def audio_prepare(self):
        return CallAudio.prepare(self.phone_address())

    def audio_attach(self, handle, rep):
        """One fresh graph read: checked, and the edges resolved from the SAME
        read (review: they came from a second, unchecked read). The service's
        own report still counts for a definite violation."""
        if rep and rep.get("violation"):
            return handle.attach(rep)                  # raises
        try:
            objs = links.dump()
            fresh = links.check(objs, call_active=bool(rep and rep.get("call_streams")), own=handle.own(),
                                phone_address=self.phone_address(), pulse_defaults=None,
                                require_address=True)
        except Exception:
            return False                               # unreadable now: the service's rules decide
        was = handle.attached
        done = handle.attach(fresh, objs)
        if done and not was:
            self._phone_volume_max()
        return done

    def _phone_volume_max(self):
        """Report full speaker volume to the phone (AT+VGS=15). The iPhone keeps an
        in-call volume per hands-free device and sends it as +VGS, which PipeWire
        applies to the far-side stream (seen: the built-in pairing at 4/15, -38 dB)."""
        def setit():
            self.ag = self._find_ag()
            props = dbus.Interface(self.session.get_object(TEL, self.ag), "org.freedesktop.DBus.Properties")
            before = int(props.Get(AG_IFACE, "SpeakerVolume"))
            props.Set(AG_IFACE, "SpeakerVolume", dbus.Byte(15))
            return before
        try:
            before = self.lt.run(setit, timeout=3)
            log.info("phone speaker volume was %s/15, set to 15", before)
        except Exception as e:
            log.error("could not set phone speaker volume: %s: %s", type(e).__name__, e)

    def audio_keep_level(self, handle):
        handle.keep_far_side_level()

    def routing_check(self, call_active=False, handle=None, early=None):
        own = handle.own() if handle is not None else None
        return links.check(call_active=call_active, own=own, phone_address=self.phone_address(),
                           require_address=True, early=early)

    # ---------- the microphone rule ----------
    # No D-Bus here: these run on the poll thread, so only the address already
    # cached is used (phone_address() can block 3 s).

    def uplink_remove_foreign(self):
        return links.remove_foreign_uplink_links(getattr(self, "_phone_addr", None))

    def uplink_remove_ids(self, ids):
        """The removals only, for ids the check's own graph read just named (the fast path)."""
        return links.remove_links_by_id(ids)

    def uplink_links_snapshot(self):
        """Raw text of `pw-link -l -I` (about 5 ms), or None. The fast path compares it with the
        last one and never parses it; a failure or a timeout is None and the poll is the backstop."""
        try:
            r = subprocess.run(["pw-link", "-l", "-I"], capture_output=True, text=True, timeout=0.5)
            return r.stdout if r.returncode == 0 else None
        except Exception:
            return None

    def uplink_monitor_open(self):
        """The held `pw-link -m -l -I` child (a trigger only: a line that starts with "+" is a new
        link). Dies with the service like the other children (PR_SET_PDEATHSIG)."""
        from .uplink_fast import PopenMonitor
        return PopenMonitor(_spawn(["pw-link", "-m", "-l", "-I"], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL))

    def uplink_probe(self, serial):
        try:
            return links.probe_uplink(links.dump(), serial, getattr(self, "_phone_addr", None))
        except Exception:
            return "unknown"

    def uplink_set_mute(self, serial, on):
        return links.set_uplink_mute(serial, on, phone_address=getattr(self, "_phone_addr", None))

    def uplink_unmute_all(self):
        return links.unmute_all_uplinks(getattr(self, "_phone_addr", None))

    def phone_address(self):
        """the phone's address (cached); None if it cannot be resolved now."""
        if getattr(self, "_phone_addr", None) is None:
            try:
                self._phone_addr = self.lt.run(self._device_address, timeout=3)
            except Exception:
                return None
        return self._phone_addr

    PAIRING_TTL = 30.0

    def pairing_status(self):
        """Read-only: is the auto-accept pairing agent running, and does any
        controller accept pairings or advertise itself? (A system update can
        re-enable bt-agent; this makes it visible.) Never blocks the caller or
        the telephony loop thread: a cached value is returned and refreshed out
        of process (systemctl, busctl) in the background; None = not read yet."""
        cache = getattr(self, "_pairing", None)
        now = time.monotonic()
        if (cache is None or now - cache[0] > self.PAIRING_TTL) and not getattr(self, "_pairing_busy", False):
            self._pairing_busy = True
            threading.Thread(target=self._refresh_pairing, daemon=True, name="pairing-status").start()
        return dict(cache[1]) if cache else {"agent_active": None, "pairable": None, "discoverable": None}

    def _refresh_pairing(self):
        out = {"agent_active": None, "pairable": None, "discoverable": None}
        try:
            r = subprocess.run(["systemctl", "--user", "is-active", "bt-agent.service"],
                               capture_output=True, text=True, timeout=3)
            out["agent_active"] = r.stdout.strip() == "active"
        except Exception:
            pass
        try:
            r = subprocess.run(["busctl", "--system", "--json=short", "call", "org.bluez", "/",
                                "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"],
                               capture_output=True, text=True, timeout=3, check=True)
            ads = [i["org.bluez.Adapter1"] for i in json.loads(r.stdout)["data"][0].values()
                   if "org.bluez.Adapter1" in i]
            out["pairable"] = any(bool(a.get("Pairable", {}).get("data")) for a in ads)
            out["discoverable"] = any(bool(a.get("Discoverable", {}).get("data")) for a in ads)
        except Exception:
            pass
        self._pairing = (time.monotonic(), out)
        self._pairing_busy = False

    def audio_started(self, handle):
        """Has this handle started any process (player, recorder, edge)?"""
        return handle.player is not None or bool(handle.edges)

    def audio_flush(self, handle):
        return handle.tx_flush()

    def audio_alive(self, handle):
        return handle.alive()

    def audio_stop(self, handle):
        handle.stop()

    def warm_greeting(self, text, voice="auto", floor=False):
        """Render the greeting ahead of the first call (the speech server needs about a second for it), so the
        caller does not wait in silence. `floor` as for play_greeting. Best effort; never raises."""
        try:
            render_speech(text, voice, floor)
        except Exception as e:
            log.info("greeting not rendered ahead of time (%s)", type(e).__name__)

    def play_greeting(self, handle, text):
        """Returns the PCM it played (16 kHz mono s16le, the call rate: no resampling): voicemail checks its length
        against the notice and keeps it as greeting.wav. greeting_floor (set by the service, true only with voicemail
        on): the speech server's render must reach the voiced-length floor, else flite speaks it."""
        pcm = render_speech(text, getattr(self, "greeting_voice", "auto"), getattr(self, "greeting_floor", False))
        handle.play_pcm(pcm)
        return pcm

    def play_pcm(self, handle, pcm):
        """Raw PCM into the call by the greeting's path (the voicemail tone)."""
        handle.play_pcm(pcm)

    def audio_far_tap(self, handle):
        """The far side of this call, in-process, for the voicemail recorder (receive only)."""
        return handle.far_tap()

    # ---------- MAP ----------

    def _device_address(self):
        om = dbus.Interface(self.system.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        return pick_device([i["org.bluez.Device1"] for i in om.GetManagedObjects().values()
                            if "org.bluez.Device1" in i])

    def _async(self, method_getter, *args, timeout=15.0):
        """Call a D-Bus method on the loop thread WITHOUT blocking it: the reply
        arrives by callback while the loop keeps serving telephony (GetCalls,
        Dial, Hangup). The caller's thread waits for the reply."""
        box, done = {}, threading.Event()

        def ok(*res):
            box["value"] = res[0] if len(res) == 1 else res
            done.set()

        def err(e):
            box["error"] = e
            done.set()

        def start():
            try:
                method_getter()(*args, reply_handler=ok, error_handler=err, timeout=timeout)
            except Exception as e:
                err(e)
        self.lt.run(start, timeout=5)
        if not done.wait(timeout + 2):
            raise TimeoutError("MAP call timed out")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _map(self):
        """The persistent MAP session (opened lazily). Runs in the caller's thread
        under map_lock. Every D-Bus call here is async or a non-introspecting
        proxy, so the shared loop thread is never held by MAP."""
        if self.map is None:
            om = self.lt.run(lambda: dbus.Interface(self.system.get_object("org.bluez", "/", introspect=False),
                                                    "org.freedesktop.DBus.ObjectManager"))
            objs = self._async(lambda: om.GetManagedObjects, timeout=5)
            addr = pick_device([i["org.bluez.Device1"] for i in objs.values() if "org.bluez.Device1" in i])
            cli = self.lt.run(lambda: dbus.Interface(self.session.get_object(OBEX, "/org/bluez/obex",
                                                                             introspect=False),
                                                     "org.bluez.obex.Client1"))
            sp = self._async(lambda: cli.CreateSession, addr, sv({"Target": "map"}), timeout=15)
            mas = self.lt.run(lambda: dbus.Interface(self.session.get_object(OBEX, sp, introspect=False),
                                                     "org.bluez.obex.MessageAccess1"))
            try:
                self._async(lambda: mas.SetFolder, "telecom/msg", timeout=10)
            except Exception:
                try:
                    self._async(lambda: cli.RemoveSession, sp, timeout=5)
                except Exception:
                    pass
                raise
            self.map = (cli, sp, mas)
        return self.map[2]

    def map_reset(self):
        with self.map_lock:
            self._map_reset_locked()

    def _map_reset_locked(self):
        cur, self.map = self.map, None
        if cur:
            try:
                self._async(lambda: cur[0].RemoveSession, cur[1], timeout=5)
            except Exception:
                pass

    def map_list(self, folder, count):
        with self.map_lock:              # the phone serves one MAP session: one operation at a time
            try:
                mas = self._map()
                msgs = self._async(lambda: mas.ListMessages, folder, sv({"MaxCount": dbus.UInt16(count)}), timeout=15)
            except Exception:
                self._map_reset_locked()
                raise
        out = []
        for p, props in msgs.items():
            mid = str(p).rsplit("/", 1)[-1]
            self.msg_paths[mid] = str(p)
            out.append({"id": mid, "timestamp": str(props.get("Timestamp", "")),
                        "sender": str(props.get("SenderAddress") or props.get("Sender") or ""),
                        "size": int(props.get("Size", 0)), "read": bool(props.get("Read", False)),
                        "type": str(props.get("Type", ""))})
        out.sort(key=lambda m: m["timestamp"], reverse=True)
        return out

    def _wait_transfer(self, tpath, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.tlock:
                st = self.transfers.get(tpath)
            if st in ("complete", "error"):
                return st
            time.sleep(0.1)
        return "timeout"

    def map_get_body(self, mid):
        with self.map_lock:
            return self._map_get_body(mid)

    def map_push(self, bmsg, timeout):
        with self.map_lock:
            return self._map_push(bmsg, timeout)

    def _map_get_body(self, mid):
        path = self.msg_paths.get(mid)
        if not path:
            raise KeyError("unknown message id; list first")
        d = paths.ensure_private_dir(paths.runtime_dir())
        fd, target = tempfile.mkstemp(dir=d, suffix=".bmsg")
        os.close(fd)
        try:
            msg = self.lt.run(lambda: dbus.Interface(self.session.get_object(OBEX, path, introspect=False),
                                                     "org.bluez.obex.Message1"))
            tpath, _ = self._async(lambda: msg.Get, target, False, timeout=10)
            if self._wait_transfer(str(tpath), 15) != "complete":
                raise RuntimeError("fetch failed")
            from .text import parse_bmessage_body
            with open(target, encoding="utf-8", errors="replace") as f:
                return parse_bmessage_body(f.read())
        finally:
            os.unlink(target)

    def _map_push(self, bmsg, timeout):
        d = paths.ensure_private_dir(paths.runtime_dir())
        fd, target = tempfile.mkstemp(dir=d, suffix=".bmsg")
        with os.fdopen(fd, "w", newline="") as f:
            f.write(bmsg)
        try:
            try:
                mas = self._map()
            except Exception as e:
                err = RuntimeError(f"MAP session unavailable: {type(e).__name__}")
                err.before_push = True
                raise err
            try:
                tpath, _ = self._async(lambda: mas.PushMessage, target, "outbox",
                                       sv({"Transparent": False, "Retry": True, "Charset": "utf8"}), timeout=10)
            except dbus.DBusException as e:
                self.map = None
                if e.get_dbus_name() not in DEFINITE_REJECTIONS:
                    # Anything but a definite rejection before sending may still send: unknown.
                    raise RuntimeError(f"PushMessage outcome unknown: {e.get_dbus_name()}") from None
                err = RuntimeError(f"PushMessage refused: {e.get_dbus_name()}")
                err.before_push = True
                raise err
            return self._wait_transfer(str(tpath), timeout)
        finally:
            os.unlink(target)


# obexd errors that mean the message was rejected before anything was sent.
DEFINITE_REJECTIONS = ("org.bluez.obex.Error.Forbidden", "org.bluez.obex.Error.InvalidArguments",
                       "org.bluez.obex.Error.NotAuthorized", "org.freedesktop.DBus.Error.InvalidArgs")


def sv(d):
    """An a{sv} dictionary. The MAP proxies do not introspect, so dbus-python
    would otherwise guess a{ss}/a{sq}/a{sb} from the values and obexd would
    reject every call (found in review; never deployed)."""
    return dbus.Dictionary(d, signature="sv")


def _addr_key(addr):
    """A Bluetooth address in one form for comparing (case and separator vary)."""
    return str(addr or "").strip().upper().replace("_", ":")


def gateway_for(session, address):
    """The path of the one audio gateway that carries this Bluetooth address
    (the service and the crash guard both use it). Raises RuntimeError without
    an address, and unless exactly one gateway listed carries it."""
    mine = gateways_for(session, address)
    if len(mine) != 1:
        raise RuntimeError("no audio gateway for the phone (HFP not connected)")
    return mine[0]


def gateways_for(session, address):
    """Every audio gateway listed that carries this Bluetooth address (the
    phone can show up on two controllers at once). Raises RuntimeError without
    an address."""
    want = _addr_key(address)
    if not want:
        raise RuntimeError("the phone's address cannot be resolved")
    mgr = dbus.Interface(session.get_object(TEL, TEL_ROOT), "org.ofono.Manager")
    mine = []
    modems = mgr.GetModems(timeout=2)          # a{oa{sv}}: object path -> properties
    for path in modems:
        try:
            props = dbus.Interface(session.get_object(TEL, str(path)), "org.freedesktop.DBus.Properties")
            got = _addr_key(props.Get(AG_IFACE, "Address", timeout=2))
        except Exception:
            continue                           # an unreadable address is never the phone's
        if got == want:
            mine.append(str(path))
    return mine


def pick_device(devices, name=None):
    """The phone can be paired on several controllers (built-in and a USB
    adapter): use the connected pairing. Fall back to the only paired one.
    The name is the configured one, resolved NOW (a default argument is bound when the function is defined)."""
    name = name or phone_name()
    paired = [d for d in devices if str(d.get("Name", "")) == name and bool(d.get("Paired", False))]
    connected = [d for d in paired if bool(d.get("Connected", False))]
    for group in (connected, paired):
        if len(group) == 1:
            return str(group[0]["Address"])
    raise RuntimeError(f"cannot pick {name}: {len(paired)} paired, {len(connected)} connected")


# ---------- speech for greetings ----------

_speech_cache = {}
SPEECH_SERVER = "http://127.0.0.1:8084"      # the owner's local speech server (Phonon), if one runs: THIS machine only
SPEECH_SERVER_TIMEOUT = 6.0                  # for the whole greeting; a slow or absent server means flite


def _resample_to_rate(pcm, rate_in):
    """s16le mono at rate_in -> s16le mono at RATE, linear interpolation (a greeting, not music)."""
    import array
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    if rate_in == RATE or not a:
        out = a
    else:
        n = int(len(a) * RATE / rate_in)
        step = rate_in / RATE
        out = array.array("h", bytes(2 * n))
        last = len(a) - 1
        for i in range(n):
            x = i * step
            j = int(x)
            f = x - j
            out[i] = int(a[j] + (a[min(j + 1, last)] - a[j]) * f)
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def _server_speech(text, base=SPEECH_SERVER, timeout=SPEECH_SERVER_TIMEOUT, opener=None, floor=False):
    """The greeting in the owner's own voice, from the local speech server, as 16 kHz PCM; None when there is no
    server, it is slow, or anything about its answer is off (then flite speaks). With `floor` (voicemail on), also
    None for a render under the voiced-length floor; without it, as before voicemail. Loopback only: the address is
    fixed, so the greeting text never leaves this machine. Never raises."""
    import json
    import urllib.request
    try:
        req = urllib.request.Request(base + "/v1/audio/speech/stream", data=json.dumps({"input": text}).encode(),
                                     headers={"content-type": "application/json"})
        deadline = time.monotonic() + timeout
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            rate = int(resp.headers.get("X-Sample-Rate") or 0)
            if not 8000 <= rate <= 48000:
                return None
            chunks, size = [], 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > rate * 2 * 60 or time.monotonic() > deadline:      # a minute of audio, or too slow
                    return None
        pcm = _resample_to_rate(b"".join(chunks), rate)
        if len(pcm) < RATE // 5 * 2:                                          # under 0.2 s is not a greeting
            return None
        if floor and not greeting_whole(text, pcm):
            # A 200 that ends early (0.3 s of a 6 s notice, or padded with silence) would be cached and played to
            # every caller: flite instead
            log.warning("the speech server's greeting was cut short (%.1f s voiced, %.1f s in all, for %d characters);"
                        " flite speaks it", voiced_s(pcm), len(pcm) / (RATE * 2), spoken_len(text))
            return None
        return pcm
    except Exception:
        return None


def _flite_speech(text):
    d = paths.ensure_private_dir(paths.runtime_dir())
    fd, wav = tempfile.mkstemp(dir=d, suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(["flite", "-t", text, "-o", wav], check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", wav, "-f", FORMAT,
                               "-ac", str(CHANNELS), "-ar", str(RATE), "-"],
                              check=True, timeout=30, capture_output=True).stdout
    except FileNotFoundError as e:
        raise RuntimeError(f"text-to-speech not available ({e.filename} missing)") from None
    finally:
        os.unlink(wav)


def render_speech(text, voice="auto", floor=False):
    """Text -> raw s16le 16 kHz mono PCM, cached in memory per voice and floor. voice "auto": the local speech server
    (Phonon) when it answers, else flite; "flite": flite only. `floor` (voicemail on): the server's render must reach
    the voiced-length floor; a render cached without it is never used with it. The greeting is not secret, so it may
    appear in flite's argv; with the speech server it goes to this machine's loopback address only."""
    key = (voice, text, bool(floor))
    if key in _speech_cache:
        return _speech_cache[key]
    pcm = _server_speech(text, floor=bool(floor)) if voice == "auto" else None
    used = "the local speech server"
    if pcm is None:
        pcm, used = _flite_speech(text), "flite"
    log.info("greeting voice: %s", used)
    _speech_cache[key] = pcm
    return pcm


# ---------- call audio ----------

def _pactl(*args, timeout=5):
    return subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=timeout, check=True).stdout


def unload_leftover_modules():
    """Remove any call_rx/call_tx null sinks left by an earlier crash."""
    removed = []
    for line in _pactl("list", "modules", "short").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and re.search(r"sink_name=call_(rx|tx)\b", parts[2]):
            try:
                _pactl("unload-module", parts[0])
                removed.append(parts[0])
            except subprocess.CalledProcessError:
                pass
    return removed


def _find_stream(kind):
    """kind: 'sink-inputs' or 'source-outputs'. Returns (id, current target index)
    of the bluez call stream, or (None, None)."""
    cur = target = None
    for line in _pactl("list", kind).splitlines():
        m = re.match(r"(Sink Input|Source Output) #(\d+)", line)
        if m:
            cur, target = m.group(2), None
            continue
        t = re.match(r"\s+(Sink|Source): (\d+)", line)
        if t and cur:
            target = t.group(2)
        elif cur and re.search(r'node\.name = "bluez_(input|output)\.', line):
            return cur, target
    return None, None


def _index_of(kind, name):
    """Index of a sink or source by name (kind: 'sinks' or 'sources')."""
    for line in _pactl("list", kind, "short").splitlines():
        parts = line.split("\t")
        if len(parts) > 1 and parts[1] == name:
            return parts[0]
    return None


# Resolved once at import, in the parent: the code between fork and exec does
# nothing but this one call (review: importing ctypes and loading libc after
# fork in a threaded process can deadlock the child).
_PRCTL = ctypes.CDLL(None, use_errno=True).prctl
_PR_SET_PDEATHSIG = 1


def _die_with_parent():
    """preexec_fn: the child gets SIGTERM when its spawning thread ends. Every
    child is spawned from _SPAWNER, a thread that lives as long as the process,
    so that means: when the service process ends (on top of systemd's
    control-group kill). If prctl fails, the child exits instead of running
    unprotected."""
    if _PRCTL(_PR_SET_PDEATHSIG, signal.SIGTERM) != 0:
        os._exit(127)


class _Spawner(threading.Thread):
    """One thread for the whole process that starts every child. PR_SET_PDEATHSIG
    is tied to the THREAD that forked (prctl(2)): spawning from the call-loop
    thread meant all children died the moment that thread returned (e.g. at
    shutdown, before the hang-up was confirmed). This thread never returns."""

    def __init__(self):
        super().__init__(daemon=True, name="child-spawner")
        self.jobs = queue.Queue()

    def run(self):
        while True:
            argv, kw, box, done = self.jobs.get()
            try:
                box["proc"] = subprocess.Popen(argv, preexec_fn=_die_with_parent, **kw)
            except Exception as e:
                box["error"] = e
            done.set()

    def spawn(self, argv, timeout=10.0, **kw):
        if threading.current_thread() is self:
            return subprocess.Popen(argv, preexec_fn=_die_with_parent, **kw)
        box, done = {}, threading.Event()
        self.jobs.put((argv, kw, box, done))
        if not done.wait(timeout):
            raise RuntimeError(f"starting {argv[0]} did not finish within {timeout:g} s")
        if "error" in box:
            raise box["error"]
        return box["proc"]


_SPAWNER = _Spawner()
_SPAWNER.start()


def _spawn(argv, **kw):
    return _SPAWNER.spawn(argv, **kw)


def send_whole_or_drop(sock, chunk):
    """One chunk of far-side audio to one non-blocking reader; never blocks the
    call. False when the reader must be closed.

    A reader whose buffer is full loses this chunk whole (measured: a 640 byte
    send into a full AF_UNIX stream buffer is refused, not cut; a stalled
    reader has about 3 s queued by then), and its framing stays aligned. A
    send that takes only part of the chunk is not expected, but it would leave
    the reader cut mid-sample with no way to find the boundary again, so that
    reader is closed: it sees the end of the stream, not noise."""
    try:
        return sock.send(chunk) == len(chunk)
    except BlockingIOError:
        return True
    except OSError:
        return False


class TxCushion:
    """A small jitter buffer between speech clients and the player.

    pw-play has no cushion of its own: it plays whatever is in its stdin pipe
    each graph cycle, so a frame that arrives a few ms late becomes a gap
    (tests/bench_player_jitter.py: 14 gaps per 4 s under 0-15 ms jitter at
    every pw-play latency; 0 with a 120 ms head start). The first voice-loop
    call on 1c sounded choppy for exactly this reason.

    Each burst is primed: the first PREBUF of audio is held, then written,
    and the rest follows as it arrives, so PREBUF sits in the pipe as a
    cushion. The pipe never holds more than MAX_AHEAD (the rest waits here),
    so drop() can cut what is queued. When the pipe level (audio written
    minus time played) reaches zero, the next data primes again. A burst
    shorter than PREBUF is flushed after PREBUF with no new data. Odd bytes
    are carried so samples never misalign. pump() is called every ~10 ms."""

    PREBUF = 0.15        # s: added before the agent's voice starts, per burst
    MAX_AHEAD = 0.30     # s: most audio ever in the player's pipe
    BYTES_PER_S = RATE * CHANNELS * 2

    def __init__(self, write, clock=time.monotonic):
        self.write, self.clock = write, clock
        self.lock = threading.Lock()
        self.pending = bytearray()
        self.carry = b""
        self.playing = False
        self.play_start = 0.0
        self.written = 0
        self.last_data = None
        self.primes = 0          # bursts started (for tests and logs)
        self.underruns = 0       # times the pipe ran dry with audio still coming
        self.fed_bytes = 0       # everything clients wrote, whole samples (for the summary line)
        self.played_bytes = 0    # everything handed to the player, over all bursts
        self.dropped_bytes = 0   # everything drop() threw away

    def level(self, now):
        return self.written / self.BYTES_PER_S - (now - self.play_start) if self.playing else 0.0

    def feed(self, data):
        with self.lock:
            data = self.carry + data
            even = len(data) & ~1
            self.carry = data[even:]
            self.pending += data[:even]
            self.fed_bytes += even
            self.last_data = self.clock()
        self.pump()

    def new_client(self):
        with self.lock:
            self.carry = b""

    def drop(self):
        """Drop everything not yet in the pipe; returns the seconds dropped. At
        most MAX_AHEAD that is already in the pipe still plays."""
        with self.lock:
            n = len(self.pending)
            self.pending.clear()
            self.carry = b""
            self.dropped_bytes += n
        return n / self.BYTES_PER_S

    def summary(self):
        """Numbers only, for one log line when the call's audio stops: seconds
        of speech clients wrote, seconds handed to the player, seconds dropped
        (flushes), seconds still waiting here, bursts and underruns."""
        with self.lock:
            sec = lambda n: round(n / self.BYTES_PER_S, 2)
            return {"written_s": sec(self.fed_bytes), "played_s": sec(self.played_bytes),
                    "dropped_s": sec(self.dropped_bytes), "left_s": sec(len(self.pending)),
                    "bursts": self.primes, "underruns": self.underruns}

    def pump(self):
        with self.lock:
            now = self.clock()
            if self.playing and self.level(now) <= 0:
                if self.pending:
                    self.underruns += 1
                self.playing = False            # ran dry: the next audio primes again
            if not self.playing:
                ready = len(self.pending) >= self.PREBUF * self.BYTES_PER_S
                short_done = self.pending and self.last_data is not None and now - self.last_data >= self.PREBUF
                if not (ready or short_done):
                    return
                self.playing, self.play_start, self.written = True, now, 0
                self.primes += 1
            room = int((self.MAX_AHEAD - self.level(now)) * self.BYTES_PER_S) & ~1
            if room <= 0 or not self.pending:
                return
            chunk = bytes(self.pending[:room])
            del self.pending[:len(chunk)]
        if self.write(chunk):                   # outside the lock: the write is bounded but not instant
            with self.lock:
                self.written += len(chunk)
                self.played_bytes += len(chunk)


class CallAudio:
    """Per-call audio with service-made links (design 1c).

    WirePlumber never links the phone's call streams (node.autoconnect = false
    by rule). For each call the service starts its own native player
    (sparephone-tx) and recorder (sparephone-rx), both unlinked, then creates
    exactly four edges, each held by a `pw-link -m` child (a monitor-mode link
    does not linger: it lives exactly as long as that child):

        sparephone-tx:output  -> call_tx:playback_MONO     (made first)
        call_rx:monitor_MONO  -> sparephone-rx:input
        call_tx:monitor_MONO  -> phone SCO sink input      (phone edges last)
        phone SCO source out  -> call_rx:playback_MONO

    Every child dies with the service (PR_SET_PDEATHSIG + the unit's control
    group). If any child exits early the handle is dead: the service tears the
    rest down and fails the call closed. Teardown removes the phone edges first.
    With the service stopped nothing links: a failure means no audio, never a
    microphone. Nothing is written to disk here (a voicemail message is written by the
    service, from a far_tap(): sparephone/voicemail.py)."""

    LINK_ORDER = ("player", "recorder", "uplink", "far")

    def __init__(self):
        self.modules = []              # kept for the guard state format; always empty now
        self.prev_source = None
        self.player = self.recorder = None
        self.edges = {}                # name -> Popen of the held pw-link -m
        self.servers = []
        self.rx_clients = []
        self.taps = []                 # voicemail recorders reading the far side (FarTap: never blocks the pump)
        self.lock = threading.Lock()   # rx clients and taps only; never held across a pipe write
        self.wlock = threading.Lock()  # one writer into the player at a time
        self.stopping = threading.Event()
        # attach and stop never interleave: a poll that read this handle before a
        # release must not start a player, recorder or edge after stop() ran
        self.alock = threading.Lock()
        self.attached = False
        self.phone_nodes = None        # ((id, serial) of uplink, of far) the phone edges were made for
        self.relinks = 0               # times the phone edges were re-made (audio link reopened)
        self.ports_unresolved = None   # last reason _ports returned None (logged once per reason)
        self.level_warned = False
        self.rx_peak = 0                # loudest far-side sample this call (of 32767)

    @classmethod
    def prepare(cls, phone_address=None):
        """Refuse a call unless the routing config is active (sinks present, no
        legacy per-call sinks, routing safe right now)."""
        for line in _pactl("list", "modules", "short").splitlines():
            if re.search(r"sink_name=call_(rx|tx)\b", line):
                raise RuntimeError("legacy call_rx/call_tx modules are loaded; the guard must remove them")
        if not links.sinks_present():
            raise RuntimeError("call_rx/call_tx sinks missing: routing config not installed or not loaded")
        rep = links.check(phone_address=phone_address, require_address=True)
        if not rep["ok"]:
            raise RuntimeError(f"routing not safe: {rep}")
        return cls()

    def own(self):
        """The pids links.check may accept as our player and recorder."""
        return {k: p.pid for k, p in (("player", self.player), ("recorder", self.recorder)) if p}

    def alive(self):
        """False as soon as any child we started (player, recorder, an edge) exited."""
        procs = [p for p in (self.player, self.recorder) if p] + list(self.edges.values())
        return all(p.poll() is None for p in procs)

    PHONE_EDGES = ("uplink", "far")
    OWN_EDGES = ("player", "recorder")

    def attach(self, rep, objs=None):
        """Never starts anything once stop() has begun (returns False): a poll
        that snapshotted this handle before a release (e.g. a timed-out
        Answer) would otherwise start a player and recorder nothing stops."""
        with self.alock:
            if self.stopping.is_set():
                return False
            return self._attach(rep, objs)

    def _attach(self, rep, objs=None):
        """Called every poll, before and after the call audio is up, with a report
        made from `objs` (the same graph read the edges are resolved from).
        Returns True while all four edges exist and the report says ready.

        Raises only for a definite violation or a dead child; any other not-ok
        or unreadable report returns False, and the service's two-read rule and
        grace decide (review: one not-ok read used to end the call).

        Edges are staged: the player and recorder edges first; the phone's two
        only once the report shows both of ours linked. If the phone reopens
        its audio link (new stream nodes), the stale phone edges are ended and
        made again from this read (self.relinks counts it)."""
        if rep.get("violation"):
            raise RuntimeError("routing violation: " + _reasons(rep))
        if not self.alive():
            raise RuntimeError("a player, recorder or link process exited")
        if rep.get("unreadable") or not rep.get("ok"):
            return False
        if not rep.get("call_streams"):
            return False                               # streams not there (yet, or gone)
        if self.player is None:
            self._start_player_recorder()
            return False
        if objs is None:
            return bool(self.attached and rep.get("ready"))
        want = self._ports(objs)
        if want is None:
            return False
        if self.phone_nodes is not None and want["nodes"] != self.phone_nodes:
            # A new generation of a phone stream: its edge points at a node that is
            # gone. End only that edge (the other stream may be unchanged and still
            # linked); it is made again below.
            log.warning("the phone reopened its audio link; re-making its edge")
            for name, old, new in zip(self.PHONE_EDGES, self.phone_nodes, want["nodes"]):
                if old != new:
                    p = self.edges.pop(name, None)
                    if p:
                        _end(p)
            self.phone_nodes = None
            self.relinks += 1
            self.attached = False
        missing_own = [n for n in self.OWN_EDGES if n not in self.edges]
        if missing_own:
            self._make_edges(want, missing_own)
            return False
        if not (rep.get("player_linked") and rep.get("recorder_linked")):
            return False                               # ours first, confirmed, then the phone's
        missing_phone = [n for n in self.PHONE_EDGES if n not in self.edges]
        if missing_phone:
            self._make_edges(want, missing_phone)
            self.phone_nodes = want["nodes"]
            return False
        if rep.get("ready"):
            self.attached = True
            return True
        return False

    def _start_player_recorder(self):
        common = ["--raw", f"--rate={RATE}", f"--channels={CHANNELS}", f"--format={FORMAT[:3]}"]
        self.player = _spawn(["pw-play", *common, "-P",
                              '{ node.name = "%s" node.autoconnect = false }' % links.TX_PLAYER, "-"],
                             stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        os.set_blocking(self.player.stdin.fileno(), False)   # see _write_player
        if self.stopping.is_set():
            return                                     # stop() is waiting: start nothing more
        self.recorder = _spawn(["pw-record", *common, "-P",
                                '{ node.name = "%s" node.autoconnect = false }' % links.RX_RECORDER, "-"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._start_rx()
        self._start_tx()

    def _ports(self, objs):
        """Port ids for the four edges, all from ONE graph read; None if any
        endpoint is missing or ambiguous (then we wait, unlinked)."""
        nodes, ports, _links, _defaults, clients = links._index_all(objs)

        def node_ids(pred):
            return [i for i, p in nodes.items() if pred(p)]

        def port(node_id, direction, name=None):
            ids = [i for i, p in ports.items() if p.get("node.id") == node_id
                   and p.get("port.direction") == direction and (name is None or p.get("port.name") == name)]
            return ids[0] if len(ids) == 1 else None

        def one(ids):
            return ids[0] if len(ids) == 1 else None

        def is_ours(proc, name):
            return lambda p: p.get("node.name") == name and str(
                links.node_pid(nodes, clients, next(i for i, q in nodes.items() if q is p))) == str(proc.pid)
        player = one(node_ids(is_ours(self.player, links.TX_PLAYER)))
        recorder = one(node_ids(is_ours(self.recorder, links.RX_RECORDER)))
        tx = one(node_ids(lambda p: p.get("node.name") == "call_tx" and p.get("media.class") == links.SINK_CLASS))
        rx = one(node_ids(lambda p: p.get("node.name") == "call_rx" and p.get("media.class") == links.SINK_CLASS))
        up = one(node_ids(lambda p: links._is_call_stream(p) and "Input" in str(p.get("media.class"))))
        far = one(node_ids(lambda p: links._is_call_stream(p) and "Output" in str(p.get("media.class"))))
        missing = [n for n, v in (("player", player), ("recorder", recorder), ("call_tx", tx), ("call_rx", rx),
                                  ("uplink", up), ("far", far)) if v is None]
        if missing:
            why = "missing or ambiguous: " + ", ".join(missing)
            if why != self.ports_unresolved:
                log.info("call audio edges waiting: %s", why)
                self.ports_unresolved = why
            return None
        want = {
            "player": (port(player, "out"), port(tx, "in", "playback_MONO")),
            "recorder": (port(rx, "out", "monitor_MONO"), port(recorder, "in")),
            "uplink": (port(tx, "out", "monitor_MONO"), port(up, "in")),
            "far": (port(far, "out"), port(rx, "in", "playback_MONO")),
        }
        if any(None in pair for pair in want.values()):
            why = "a port is missing or ambiguous: " + ", ".join(k for k, v in want.items() if None in v)
            if why != self.ports_unresolved:
                log.info("call audio edges waiting: %s", why)
                self.ports_unresolved = why
            return None
        self.ports_unresolved = None
        # Node ids are recycled quickly (a reopened uplink came back with the SAME
        # id on the bench); object.serial is never reused. Both identify the generation.
        want["nodes"] = tuple((i, nodes[i].get("object.serial")) for i in (up, far))
        return want

    def _make_edges(self, want, names):
        """Spawn the held pw-link -m children for `names`, from port ids that
        came from the same graph read as the report that allowed it."""
        for name in self.LINK_ORDER:
            if self.stopping.is_set():
                return                                 # stop() is waiting: no further edge
            if name not in names or name in self.edges:
                continue
            out_port, in_port = want[name]
            self.edges[name] = _spawn(["pw-link", "-m", str(out_port), str(in_port)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _start_rx(self):
        proc = self.recorder
        srv = bind_private_unix(paths.audio_rx_socket())
        srv.listen(4)
        self.servers.append(srv)

        def accept():
            while not self.stopping.is_set():
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                if peer_uid(c) != os.getuid():
                    c.close()
                    continue
                c.setblocking(False)
                with self.lock:
                    self.rx_clients.append(c)

        def pump():
            while not self.stopping.is_set():
                try:
                    chunk = proc.stdout.read(FRAME_BYTES)
                except (OSError, ValueError):
                    return
                if not chunk:
                    return
                if len(chunk) >= 2:
                    peak = max(abs(v) for v in memoryview(chunk[: len(chunk) & ~1]).cast("h"))
                    if peak > self.rx_peak:
                        self.rx_peak = peak
                with self.lock:
                    for t in self.taps:
                        t.push(chunk)          # put_nowait: a full tap drops, the pump never waits
                    for c in list(self.rx_clients):
                        if not send_whole_or_drop(c, chunk):
                            self.rx_clients.remove(c)
                            c.close()

        for fn in (accept, pump):
            threading.Thread(target=fn, daemon=True).start()

    def _start_tx(self):
        """One tx client at a time writes speech, through the jitter buffer
        (TxCushion), into the player's stdin."""
        srv = bind_private_unix(paths.audio_tx_socket())
        srv.listen(1)
        self.servers.append(srv)
        self.cushion = TxCushion(self._write_player)

        def feeder():                           # keeps the cushion moving between and after clients
            while not self.stopping.is_set():
                try:
                    self.cushion.pump()
                except Exception as e:
                    log.error("tx cushion: %s", e)
                self.stopping.wait(0.01)
        threading.Thread(target=feeder, daemon=True, name="tx-cushion").start()

        def serve():
            while not self.stopping.is_set():
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                if peer_uid(c) != os.getuid():
                    c.close()
                    continue
                self.cushion.new_client()       # an odd byte from the last client is not ours
                try:
                    while not self.stopping.is_set():
                        data = c.recv(FRAME_BYTES * 4)
                        if not data:
                            break
                        self.cushion.feed(data)       # a disconnect lets the rest play out
                except (OSError, ValueError):
                    pass
                finally:
                    c.close()

        threading.Thread(target=serve, daemon=True).start()

    def far_tap(self):
        """A FarTap fed by the pump until stop() (which ends it) or its close()."""
        tap = FarTap(on_close=self._untap)
        with self.lock:
            if self.stopping.is_set():
                tap.end()
            else:
                self.taps.append(tap)
        return tap

    def _untap(self, tap):
        with self.lock:
            if tap in self.taps:
                self.taps.remove(tap)

    def tx_flush(self):
        """Drop queued speech (the caller started talking): returns seconds dropped."""
        c = getattr(self, "cushion", None)
        return c.drop() if c else 0.0

    def keep_far_side_level(self):
        """Best effort: with hw-volume = [ ] and state.restore-props = false the
        far side should never be scaled; if a stream is visible to Pulse and
        below 100%, put it back."""
        si, _ = _find_stream("sink-inputs")
        if not si:
            return
        vol = cur = None
        for line in _pactl("list", "sink-inputs").splitlines():
            m = re.match(r"Sink Input #(\d+)", line)
            if m:
                cur = m.group(1)
            elif re.match(r"\s+Volume:", line) and cur == si:
                p = re.search(r"(\d+)%", line)
                vol = int(p.group(1)) if p else None
                break
        if vol is not None and vol < 100:
            _pactl("set-sink-input-volume", si, "100%")
            if not self.level_warned:
                log.warning("far-side volume had dropped to %d%%; set back to 100%%", vol)
                self.level_warned = True

    def _write_player(self, data):
        """Write into the player's stdin without ever blocking for long: the
        pipe is non-blocking, each wait for room is at most 50 ms, and the write
        gives up as soon as stop() starts. An unlinked pw-play does not drain
        its stdin (checked: 400 kB never drained in 10 s), so a blocking write
        could hang forever (review of 2cb87d5). True if all was written."""
        player = self.player
        if player is None:
            return False
        fd = player.stdin.fileno()
        os.set_blocking(fd, False)     # idempotent; also set when the player starts
        view = memoryview(data)
        with self.wlock:
            while view and not self.stopping.is_set():
                try:
                    n = os.write(fd, view[:FRAME_BYTES * 8])
                    view = view[n:]
                except BlockingIOError:
                    select.select([], [fd], [], 0.05)
                except (BrokenPipeError, OSError, ValueError):
                    return False
        return not view

    def play_pcm(self, pcm, timeout=30):
        """Play raw PCM into the call through our player (returns after it is
        written plus its playing time, or at once when the call audio stops)."""
        if self.player is None or self.player.poll() is not None:
            raise RuntimeError("player not running")
        t0 = time.monotonic()
        if not self._write_player(pcm):
            raise RuntimeError("call audio stopped while playing")
        # The player consumes at real time from t0, so only what has not played
        # yet is left (review: it slept the full duration after a write that had
        # already waited most of it, leaving seconds of silence).
        left = len(pcm) / (RATE * CHANNELS * 2) - (time.monotonic() - t0)
        self.stopping.wait(max(0.0, min(timeout, left)))

    def stop(self):
        if self.attached:
            log.info("far-side peak this call: %d of 32767 (%s)", self.rx_peak,
                     "ok" if self.rx_peak >= 3000 else "LOW")
            c = getattr(self, "cushion", None)
            if c is not None:
                try:                             # numbers only; never a reason for stop() to fail
                    t = c.summary()
                    log.info("speech into this call (audio-tx): written %.2f s, played %.2f s, dropped %.2f s, "
                             "left unplayed %.2f s, bursts %d, underruns %d, relinks %d",
                             t["written_s"], t["played_s"], t["dropped_s"], t["left_s"], t["bursts"],
                             t["underruns"], self.relinks)
                except Exception:
                    pass
        self.stopping.set()                      # at once: writers give up within 50 ms
        with self.lock:                          # a voicemail recorder stops at once too (it reads b"")
            for t in self.taps:
                t.end()
            self.taps.clear()
        # Then wait out an attach already in progress (it began before stopping was
        # set), so what it starts is torn down below. An attach that begins after
        # this sees stopping under alock and starts nothing. The wait is at most
        # the one spawn in flight (_Spawner.spawn, timeout 10 s): _attach skips
        # every later spawn once stopping is set.
        with self.alock:
            pass
        _end_all([self.edges.pop(n) for n in ("far", "uplink") if n in self.edges])   # the phone's first
        # Then the player and recorder, without any lock held (a writer may be
        # waiting on the player's pipe), then their own edges.
        # The writer lock is held for at most one 50 ms wait plus one non-blocking
        # write (stopping is set), so this is bounded; closing under it means no
        # writer can touch the fd after it is closed (and possibly reused).
        if self.wlock.acquire(timeout=1):
            try:
                if self.player and self.player.stdin:
                    try:
                        self.player.stdin.close()
                    except (OSError, ValueError):
                        pass
            finally:
                self.wlock.release()
        else:
            log.error("a player writer did not give up within 1 s; ending the player anyway")
        # then player, recorder and their edges, together (not 2 s each in turn)
        _end_all([p for p in (self.player, self.recorder) if p] +
                 [self.edges.pop(n) for n in ("recorder", "player") if n in self.edges])
        for srv in self.servers:
            try:
                srv.close()
            except OSError:
                pass
        for path in (paths.audio_rx_socket(), paths.audio_tx_socket()):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        with self.lock:
            for c in self.rx_clients:
                c.close()
            self.rx_clients.clear()


def _reasons(rep):
    keys = ("bad_links", "bad_feeders", "unrecognized", "unpinned", "default_bad", "default_unknown", "problems")
    return "; ".join(f"{k}={rep.get(k)}" for k in keys if rep.get(k)) or "no reason given"


def _end(p):
    _end_all([p])


def _end_all(procs, timeout=2.0):
    """SIGTERM all, wait for all together up to `timeout`, then SIGKILL the rest
    and reap them (review: kill() without a wait left zombies)."""
    for p in procs:
        try:
            p.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    for p in procs:
        try:
            p.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for p in procs:
        if p.poll() is None:
            try:
                p.kill()
                p.wait(2)
            except (OSError, subprocess.TimeoutExpired):
                pass
