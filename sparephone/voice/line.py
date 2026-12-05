"""The phone service as a Line: the only code in the voice agent that touches the call audio.

Uses exactly the documented surface: the two raw PCM sockets (audio-rx: far side in, audio-tx: speech out)
and the control ops status, audio_flush and hangup. The same on both routes: the Mac route serves the same two sockets
while an owned call has its audio attached, so connecting before a call, or to a service without audio, fails with a
plain error.
"""
import logging
import select
import socket
import threading
import time

from . import audio
from .. import client, paths

log = logging.getLogger("sparephone.voice")


class LineError(Exception):
    pass


AUTO_ANSWER_REFUSAL = ("this call was not joined: it is incoming, and while auto_answer = true the service answers "
                       "incoming calls with its own greeting and hangs up after about half a second. Outgoing "
                       "calls are joined.")


def refuse_auto_answer(reply):
    """Raise LineError when the service's status says auto_answer is on and its call is not marked outgoing.

    The greeting only plays on an incoming call the service answered by itself; a call we placed never gets it.
    Status does not say who answered, so with the setting on only direction == "outgoing" is joined: incoming,
    missing or anything else is refused (the refusing side is the safe side). No call record: nothing to refuse."""
    reply = reply or {}
    call = reply.get("call")
    if reply.get("auto_answer") is True and call and call.get("direction") != "outgoing":
        raise LineError(AUTO_ANSWER_REFUSAL)


def _no_audio(path, why):
    return LineError(f"no call audio: cannot open {path.name}: {why}. The call audio sockets exist "
                     "only while an owned call has its audio attached (on both the Linux and the Mac route).")


def active_call(request=client.request):
    """The owned call if it is active with audio attached, else None. Raises client.ServiceDown."""
    reply = request("status", timeout=5)
    call = reply.get("call") or {}
    return call if call.get("state") == "active" and call.get("audio") else None


# A call of ours that a business's phone system transferred can ring the next extension (dialing or alerting) under
# the same call id: the line waits quietly for a person instead of ending, up to this long. Ceiling: a transfer that
# rings longer is treated as gone; raise it, or make it a brief setting, if real calls need more.
RING_MAX_S = 120.0


class ServiceLine:
    def __init__(self, call_id, request=client.request, status_every_s=1.0, max_backlog_ms=500, keep_ms=300,
                 audio_gone_s=5.0, probe_s=0.3, detach_max_s=600.0, ring_max_s=RING_MAX_S):
        self.call_id = call_id              # the one call this line serves: every control op names it
        self._request = request
        self._max_backlog = max_backlog_ms * audio.BYTES_PER_S // 1000
        self._keep_frames = max(1, keep_ms // audio.FRAME_MS)
        self._audio_gone_s = audio_gone_s
        self.stale_dropped_ms = 0           # audio discarded because the reader fell behind (counts only)
        self.stale_events = 0
        self.heard_audio = False            # any byte ever arrived on audio-rx
        self.tx_refused = 0                 # writes to audio-tx that failed or timed out (counts only)
        self.tx_slow = 0                    # writes that blocked for 50 ms or more (the service was not taking audio)
        self._detach_max_s = detach_max_s
        self._ring_max_s = ring_max_s
        self._ringing_since = None          # our call shows dialing or alerting again (a transfer ringing a person)
        self.ring_count = 0                 # status reads that found our call ringing again; the session tells a
                                            # ringing pause (a new person may answer) from a hold by it
        self._lock = threading.Lock()
        self._deciding = False              # an end-of-stream is being judged (status is being read)
        self._detached = False
        self._detached_at = None
        self.detach_count = 0               # times the audio came back after a detach
        # audio.relinked events for this call (the phone reopened its audio link; queued audio may not have played).
        # Read by the watcher from the event_seq its first status read saw; the session reads the count (the owner's
        # opener rule: an opener a relink may have cut is said again before anything heard is kept).
        self.relinks = 0
        self._event_seq = None
        self._rx = self._connect(paths.audio_rx_socket())
        try:
            self._tx = self._connect(paths.audio_tx_socket())
        except LineError:
            self._rx.close()
            raise
        self._rx.setblocking(False)
        self._tx.settimeout(0.2)
        self._check_not_dead_forward(probe_s)
        self._seed_event_seq()
        self._buf = b""
        self._eof = False
        self._over = False
        self._threads = []
        self._stop = threading.Event()
        w = threading.Thread(target=self._watch, args=(status_every_s,), daemon=True)
        w.start()

    @staticmethod
    def _connect(path):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(str(path))
        except OSError as e:
            s.close()
            raise _no_audio(path, e.strerror or e) from None
        return s

    def _check_not_dead_forward(self, probe_s):
        """Over an SSH-forwarded socket the local file exists with no call: connect succeeds and the first
        read is end-of-stream. Look (without consuming) for up to probe_s and say so like a failed connect."""
        why = None
        try:
            ready, _, _ = select.select([self._rx], [], [], probe_s)
            if ready and self._rx.recv(1, socket.MSG_PEEK) == b"":
                why = "the connection closed at once"
        except (BlockingIOError, InterruptedError):
            pass
        except OSError as e:
            why = e.strerror or str(e)
        if why:
            self._rx.close()
            self._tx.close()
            raise _no_audio(paths.audio_rx_socket(), why)

    @property
    def detached(self):
        """True while the service has stopped our audio on purpose (a call it does not own took the line)."""
        return self._detached

    def _verdict(self):
        """"ok", "no_audio" (our call, active, audio not attached right now), "held" (our call, held: a person's
        call is the active one), "ringing" (our call, dialing or alerting again: the service followed a transfer and
        the next extension is ringing) or "gone" (no call, another id, any other state, or the service not answering)."""
        try:
            reply = self._request("status", timeout=5)
        except client.ServiceDown:
            return "gone"
        if self._event_seq is None and isinstance((reply or {}).get("event_seq"), int):
            self._event_seq = reply["event_seq"]
        call = (reply or {}).get("call") or {}
        if call.get("call_id") != self.call_id:
            return "gone"
        if call.get("state") == "held":
            return "held"
        if call.get("state") in ("dialing", "alerting"):
            self.ring_count += 1           # the one counting site: every path that sees ringing reads it here
            return "ringing"
        if call.get("state") != "active":
            return "gone"
        return "ok" if call.get("audio") else "no_audio"

    def _seed_event_seq(self):
        """The relink cursor from now, before the session says anything: a relink in the first second (before the
        watcher's first status read) is counted too. A service that does not answer: the watcher seeds it later."""
        try:
            reply = self._request("status", timeout=2)
        except Exception:                   # never a reason to fail the line: the watcher seeds it on its first read
            return
        if isinstance((reply or {}).get("event_seq"), int):
            self._event_seq = reply["event_seq"]

    def _poll_relinks(self):
        """Count this call's audio.relinked events since the first status read (timeout 0: never a wait, drained in
        a bounded loop, as the pager's RelinkWatch). A service that does not answer is skipped until the next tick."""
        if self._event_seq is None:
            return
        for _ in range(8):
            try:
                reply = self._request("wait_for_event", {"types": ["audio.relinked"], "since": self._event_seq,
                                                         "timeout": 0, "call_id": self.call_id}, timeout=2)
            except client.ServiceDown:
                return
            reply = reply or {}
            ev = reply.get("event") if reply.get("status") == "ok" else None
            if not ev:
                if isinstance(reply.get("event_seq"), int):
                    self._event_seq = reply["event_seq"]
                return
            if isinstance(ev.get("seq"), int):
                self._event_seq = ev["seq"]
            if ev.get("call_id") == self.call_id:
                self.relinks += 1

    def _lost(self):
        """audio-rx ended or a write failed. That is the far end hanging up UNLESS status still shows our call, held
        or active with audio false: then the service detached its audio (it unlinks the sockets and closes the
        audio-rx clients when a call it does not own becomes the active one, then builds new sockets when ours is
        active again). Ask once, in the background so the 20 ms loop never waits on the service."""
        with self._lock:
            if self._deciding or self._eof or self._over or self._detached:
                return
            self._deciding = True
        threading.Thread(target=self._decide_loss, daemon=True).start()

    def _decide_loss(self):
        try:
            v = self._verdict()
            if v in ("held", "no_audio", "ringing"):   # ringing: a transfer, bounded by ring_max_s like the watcher's
                self._enter_detached()
            else:
                self._eof = True           # gone, or active with audio true: the stream really ended
        finally:
            self._deciding = False

    def _enter_detached(self):
        for sock in (self._rx, self._tx):
            try:
                sock.close()
            except OSError:
                pass
        self._pause()

    def _pause(self):
        """Quiet until the same call is active with audio again. Sockets the service closed are rebuilt on resume;
        sockets still open are kept."""
        with self._lock:
            if self._detached:
                return
            self._buf = b""
            self._detached_at = time.monotonic()
            self._detached = True          # last: the loop thread sees a consistent line

    def _resume(self):
        """The same call is active with audio again. Keep the sockets if they are alive (our call was only held,
        the service did not detach); drop what queued while paused. Otherwise reconnect to the new ones."""
        try:
            while True:
                data = self._rx.recv(8192)
                if not data:
                    break                  # closed meanwhile
        except BlockingIOError:
            self._buf = b""
            self.detach_count += 1
            self._detached = False
            return True
        except OSError:
            pass
        for sock in (self._rx, self._tx):
            try:
                sock.close()
            except OSError:
                pass
        return self._try_reattach()

    def _try_reattach(self):
        """New sockets exist once the service built new audio: connect to BOTH, or stay detached."""
        try:
            rx = self._connect(paths.audio_rx_socket())
            try:
                tx = self._connect(paths.audio_tx_socket())
            except LineError:
                rx.close()
                raise
        except LineError:
            return False
        rx.setblocking(False)
        tx.settimeout(0.2)
        self._rx, self._tx = rx, tx
        self._buf = b""                    # nothing from before the gap
        self.detach_count += 1
        self._detached = False
        return True

    def _poll_detached(self, v, misses):
        """One status read while detached. Returns the new miss count; sets _over when the line must end."""
        misses = misses + 1 if v == "gone" else 0
        now = time.monotonic()
        if v == "ringing":
            self._ringing_since = self._ringing_since if self._ringing_since is not None else now
        else:
            self._ringing_since = None
        if (misses >= 2 or now - self._detached_at >= self._detach_max_s
                or (self._ringing_since is not None and now - self._ringing_since >= self._ring_max_s)):
            self._over = True
        elif v == "ok":
            self._resume()
        return misses

    def _watch(self, every):
        """The call can end without the audio socket closing: ask the service before believing it.
        Gone (no call, another id, not active) counts after 2 misses in a row. A different call counts as
        gone: this line never follows a new call. Audio false ALONE must last audio_gone_s before it counts (a precaution); on timeout the line ends
        (failing toward hang-up stays the direction). This grace is harmless but it is NOT what protects a phone
        reopening its audio link: then the service keeps audio attached and the reader just hears silence for up to
        RELINK_GRACE (3 s) before audio returns or the service hangs up. A detach (see _lost) is handled apart."""
        misses, no_audio_since = 0, None
        while not self._stop.wait(every):
            v = self._verdict()
            self._poll_relinks()
            if self._detached:
                misses = self._poll_detached(v, misses)
                no_audio_since = None
                if self._over:
                    return
                continue
            if v in ("held", "ringing"):   # held: a person put our call on hold (the service keeps its audio, so
                # there is no end-of-stream). ringing: a transfer rings the next extension. Either way a bounded
                # pause, not a hang-up (same as a detach); _poll_detached ends it past its bound.
                self._ringing_since = time.monotonic() if v == "ringing" else None
                self._pause()
                misses, no_audio_since = 0, None
                continue
            if v == "gone":
                misses, no_audio_since = misses + 1, None
            elif v == "no_audio":
                misses = 0
                no_audio_since = no_audio_since if no_audio_since is not None else time.monotonic()
            else:
                misses, no_audio_since = 0, None
            if misses >= 2 or (no_audio_since is not None
                               and time.monotonic() - no_audio_since >= self._audio_gone_s):
                self._over = True
                return

    def wait(self, timeout):
        # While detached the sockets are closed (and are swapped on reattach by another thread): there is
        # nothing to select on, so just let the time pass. A closed socket here used to raise ValueError
        # and crash the caller in the middle of a call.
        rx = self._rx
        if self._detached or self._deciding or rx is None or rx.fileno() < 0:
            time.sleep(timeout)
            return
        try:
            select.select([rx], [], [], timeout)
        except (ValueError, OSError):       # closed between the check and the call
            time.sleep(timeout)

    def read_frames(self):
        if self._detached or self._deciding:
            return []
        while True:
            try:
                data = self._rx.recv(8192)
            except BlockingIOError:
                break
            except OSError:
                self._lost()
                break
            if not data:
                self._lost()
                break
            self.heard_audio = True
            self._buf += data
        self._shed_stale()
        n = len(self._buf) // audio.FRAME_BYTES
        frames = [self._buf[i * audio.FRAME_BYTES:(i + 1) * audio.FRAME_BYTES] for i in range(n)]
        self._buf = self._buf[n * audio.FRAME_BYTES:]
        return frames

    def _shed_stale(self):
        """The service queues about 3 s, measured on one machine with default socket buffers on this socket before it drops, so a reader that stalled gets old
        audio late and decides interrupts and end of turn late. When one read found more than the bound,
        keep only the newest frames and count the rest (a number, never audio). Whole frames only, taken
        from the front, so the tail stays aligned to the stream."""
        if len(self._buf) <= self._max_backlog:
            return
        whole = len(self._buf) // audio.FRAME_BYTES
        drop = max(0, whole - self._keep_frames) * audio.FRAME_BYTES
        if not drop:
            return
        self._buf = self._buf[drop:]
        ms = audio.pcm_ms(drop)
        self.stale_dropped_ms += ms
        self.stale_events += 1
        log.warning("voice line dropped stale audio dropped_ms=%d events=%d", ms, self.stale_events)

    def write(self, frame):
        if self._detached or self._deciding:
            return                           # never send audio while detached
        t0 = time.monotonic()
        try:
            self._tx.sendall(frame)
        except OSError:                      # includes a timeout: the service is not taking audio
            self.tx_refused += 1
            self._lost()
        if time.monotonic() - t0 >= 0.05:
            self.tx_slow += 1

    def _bg(self, op):
        t = threading.Thread(target=lambda: self._call(op), daemon=True)
        t.start()
        self._threads.append(t)

    def _call(self, op):
        try:
            self._request(op, {"call_id": self.call_id}, timeout=60)
        except client.ServiceDown:
            pass

    def press_key(self, digit):
        """Send ONE keypad tone into this call, by the service's send_dtmf (the op `sparephone keys` uses), off the
        20 ms loop: the service waits and plays it, which takes up to seconds. Only a single digit 0 to 9, never * or #.
        Returns poll(): None while the reply is out, then True only when the service says it sent that one digit,
        "unknown" when it says the tone may still go out, else False."""
        if not (isinstance(digit, str) and len(digit) == 1 and digit in "0123456789"):
            raise ValueError("one digit 0 to 9 only")
        box = {}

        def run():
            try:
                res = self._request("send_dtmf", {"digits": digit, "call_id": self.call_id}, timeout=60)
                status = res.get("status") if isinstance(res, dict) else None
                sent = status == "ok" and res.get("digits_sent") == 1
                # unknown or timeout: the service says the tone may still go out
                box["ok"] = True if sent else ("unknown" if status in ("unknown", "timeout") else False)
            except Exception:
                box["ok"] = False
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self._threads.append(t)
        return lambda: box.get("ok")

    def flush(self):
        self._bg("audio_flush")              # a control round trip must not stall the 20 ms loop

    def hangup(self):
        self._bg("hangup")

    def closed(self):
        return self._eof or self._over

    def close(self):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=60)
        for s in (self._rx, self._tx):
            s.close()
