"""Plain line-check tools for the Mac hardware session. They are clients of the
two audio sockets, like the voice agent's line, and need no speech or model package.

    python -B -m sparephone.linecheck rx        # read the far side of an owned call, print counts and times
    python -B -m sparephone.linecheck tx        # speak a marked stream into the call: a low tone, a beep pattern every 5 s

Each follows owned calls the way the voice agent's command does: it waits for an owned active call with audio,
joins it, reports, then waits for the next one. Stop it with Ctrl-C.

What they keep and print. `rx` keeps ONE 100 ms window of audio in memory at a time and reduces it to a level, a
voiced flag and a keypad-tone result; nothing else survives the window. It prints counts, times and ONE keypad word
(`match` when the digits it decoded are the session's test sequence, `none`, or `other`), never the digits and never
samples: a PIN typed on a later real call must not be echoed to a terminal (design review S5). Neither tool writes a file or a
log line with audio in it, and a scan in the tests holds them to that (no file call, no file module).

`inject-usb-fault` (a separate command, see `inject_usb_fault`) asks a service that was started with fault injection
armed to take its USB-class fault path once. It refuses without its flag, without a typed confirmation, off a terminal
and without an owned call that has audio. It is never run by a test against a real service.
"""
import array
import math
import socket
import sys
import time

from . import client, paths

RATE = 16000
FRAME_BYTES = 640                          # 20 ms
WINDOW_FRAMES = 5                          # 100 ms per window
EXPECTED_DIGITS = "7391"                   # the session's keypad test sequence (the only digits this tool ever reports on)
VOICED_RMS = 400                           # a window louder than this counts as voiced (assumed; recorded in the session)
LOW_TONE_HZ, BEEP_HZ = 200, 1000
BEEP_EVERY_S, BEEP_MS, BEEP_GAP_MS, BEEPS = 5.0, 150, 150, 3
LEAD_S = 0.24                              # the voice agent's lead
DTMF_LOW, DTMF_HIGH = (697, 770, 852, 941), (1209, 1336, 1477, 1633)
DTMF_KEYS = ("123A", "456B", "789C", "*0#D")
EXPECTED_LABEL = "frames at least 95 percent of expected, longest gap under 200 ms, peak at least 3000 of 32767"


def _goertzel(samples, freq):
    k = 2 * math.cos(2 * math.pi * freq / RATE)
    s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + k * s1 - s2, s1
    return s1 * s1 + s2 * s2 - k * s1 * s2


def detect_keypad(samples):
    """The keypad digit in one window of 16 kHz samples, or None. A digit needs one clear row tone and one clear
    column tone that together hold most of the window's energy, and neither group may have a close second."""
    n = len(samples)
    if n < 800:
        return None
    energy = sum(x * x for x in samples) / n
    if energy < 400 * 400 / 4:
        return None
    low = [_goertzel(samples, f) for f in DTMF_LOW]
    high = [_goertzel(samples, f) for f in DTMF_HIGH]
    li, hi = max(range(4), key=low.__getitem__), max(range(4), key=high.__getitem__)
    total = energy * n * n / 2                         # Goertzel power of a unit sine is about n^2/4 of its energy sum
    pair = low[li] + high[hi]
    if pair < 0.45 * total * 0.5:
        return None
    others_low, others_high = sorted(low)[-2], sorted(high)[-2]
    if low[li] < 4 * others_low or high[hi] < 4 * others_high:
        return None
    if not (0.25 < low[li] / max(high[hi], 1e-9) < 8):
        return None
    return DTMF_KEYS[li][hi]


class Window:
    """100 ms of audio, reduced at once to numbers. The samples are not kept."""
    __slots__ = ("peak", "rms", "voiced", "digit")

    def __init__(self, data):
        a = array.array("h")
        a.frombytes(data[:len(data) & ~1])
        if sys.byteorder == "big":
            a.byteswap()
        self.peak = max((abs(x) for x in a), default=0)
        self.rms = math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0
        self.voiced = self.rms >= VOICED_RMS
        self.digit = detect_keypad(a) if self.voiced else None


class RxStats:
    """What `rx` reports for one call, in numbers and times only."""

    def __init__(self, started):
        self.started = started
        self.frames = 0
        self.windows = 0
        self.voiced = 0
        self.first_voiced_s = None
        self.peak = 0
        self.longest_gap_s = 0.0
        self.last_frame = started
        self.digits = []
        self._last_digit = None

    def frame_arrived(self, now):
        self.longest_gap_s = max(self.longest_gap_s, now - self.last_frame)
        self.last_frame = now
        self.frames += 1

    def window_done(self, window, now):
        self.windows += 1
        self.peak = max(self.peak, window.peak)
        if window.voiced:
            self.voiced += 1
            if self.first_voiced_s is None:
                self.first_voiced_s = now - self.started
        if window.digit is not None:
            if window.digit != self._last_digit:
                self.digits = (self.digits + [window.digit])[-len(EXPECTED_DIGITS) * 2:]      # a short tail, never a log
            self._last_digit = window.digit
        else:
            self._last_digit = None

    def keypad_word(self):
        """`match` when the decoded digits end in the session's sequence and are no longer than twice it, `none` when
        there were none, else `other`. The digits themselves are never printed."""
        digits = "".join(self.digits)
        if not digits:
            return "none"
        return "match" if digits.endswith(EXPECTED_DIGITS) else "other"

    def lines(self, now):
        elapsed = max(1e-9, now - self.started)
        expected = elapsed / (FRAME_BYTES / 2 / RATE)
        first = "none" if self.first_voiced_s is None else f"{self.first_voiced_s:.2f} s"
        return [f"rx frames={self.frames} expected={expected:.0f} ratio={self.frames / expected:.3f} "
                f"longest_gap_ms={self.longest_gap_s * 1000:.0f} peak={self.peak}",
                f"rx windows={self.windows} voiced={self.voiced} first_voiced={first}",
                "rx keypad pattern=" + self.keypad_word()]


def _emit(line):
    """print, flushed: through a pipe or tee a line must show up while the call is still up, not at exit."""
    print(line, flush=True)


_NO_CALL = object()


def owned_call_with_audio(request=client.request):
    reply = request("status", timeout=5)
    call = reply.get("call") or {}
    return call if call.get("state") == "active" and call.get("audio") else None


def _follow(tag, join, *, request, emit, sleep, stop, poll_s):
    """Join each owned call with audio once. A call the service still lists after our read ended is not joined again
    (the service keeps listing a finished call for a while); a refused socket is said once per call and retried quietly
    with a growing wait; a service that is down is said once per outage. `join(emit_connect_failure)` returns True when
    it connected and read the call to its end."""
    finished = _NO_CALL                 # the call we last joined to the end (compared by the service's call id)
    refused_for = _NO_CALL              # the call whose refusal we already said
    down = False
    wait = poll_s
    while not stop():
        try:
            call = owned_call_with_audio(request)
        except client.ServiceDown as error:
            if not down:
                emit(f"{tag}: the service is not reachable ({type(error).__name__})")
            down = True
            sleep(poll_s)
            continue
        down = False
        if call is None:
            finished = refused_for = _NO_CALL
            wait = poll_s
            sleep(poll_s)
            continue
        key = call.get("call_id")
        if key == finished:
            sleep(poll_s)
            continue
        said = refused_for == key
        if join(said):
            finished, wait = key, poll_s
            continue
        refused_for = key
        sleep(wait)
        wait = min(wait * 2, 4.0)           # quiet backoff while the socket refuses (the ceiling is 4 s)


def run_rx(*, request=client.request, connect=None, clock=time.monotonic, emit=_emit, sleep=time.sleep,
           stop=lambda: False, report_every_s=5.0, poll_s=0.5):
    """Follow owned calls; for each, read the far side and report. Returns when `stop()` is true."""
    connect = connect or (lambda: _connect(paths.audio_rx_socket()))

    def join(said):
        return _read_one_call(connect, clock, emit, stop, report_every_s, said)
    _follow("rx", join, request=request, emit=emit, sleep=sleep, stop=stop, poll_s=poll_s)


def _read_one_call(connect, clock, emit, stop, report_every_s, said_refused=False):
    try:
        sock = connect()
    except OSError:
        if not said_refused:
            emit("rx: could not connect to the audio socket")
        return False
    emit("rx: joined an owned call with audio")
    stats = RxStats(clock())
    buf = bytearray()
    window = bytearray()
    next_report = stats.started + report_every_s
    try:
        while not stop():
            try:
                data = sock.recv(8192)
            except socket.timeout:
                data = None
            if data == b"":
                break
            now = clock()
            if data:
                buf += data
                while len(buf) >= FRAME_BYTES:
                    frame = bytes(buf[:FRAME_BYTES])
                    del buf[:FRAME_BYTES]
                    stats.frame_arrived(now)
                    window += frame
                    if len(window) >= FRAME_BYTES * WINDOW_FRAMES:
                        stats.window_done(Window(bytes(window)), now)
                        window.clear()
            if now >= next_report:
                for line in stats.lines(now):
                    emit(line)
                next_report = now + report_every_s
    finally:
        sock.close()
    for line in stats.lines(clock()):
        emit("final " + line)
    emit(f"rx: the session's pass line is: {EXPECTED_LABEL}")
    emit("rx: the call's audio ended; waiting for the next one")
    return True


def _connect(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(str(path))
    except OSError:
        s.close()
        raise
    return s


# ----- tx -----

def marked_stream(start_sample):
    """320 samples (20 ms) of the marked stream starting at `start_sample`: a continuous low tone, and every 5 s a
    pattern of three 150 ms beeps with 150 ms gaps (the low tone pauses during a beep)."""
    out = array.array("h")
    period = int(BEEP_EVERY_S * RATE)
    beep, gap = BEEP_MS * RATE // 1000, BEEP_GAP_MS * RATE // 1000
    for i in range(start_sample, start_sample + FRAME_BYTES // 2):
        pos = i % period
        slot, within = divmod(pos, beep + gap)
        if slot < BEEPS and within < beep:
            out.append(int(9000 * math.sin(2 * math.pi * BEEP_HZ * i / RATE)))
        else:
            out.append(int(3000 * math.sin(2 * math.pi * LOW_TONE_HZ * i / RATE)))
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def run_tx(*, request=client.request, connect=None, clock=time.monotonic, emit=_emit, sleep=time.sleep,
           stop=lambda: False, poll_s=0.5):
    connect = connect or (lambda: _connect(paths.audio_tx_socket()))

    def join(said):
        return _speak_one_call(connect, clock, emit, sleep, stop, said)
    _follow("tx", join, request=request, emit=emit, sleep=sleep, stop=stop, poll_s=poll_s)


def _speak_one_call(connect, clock, emit, sleep, stop, said_refused=False):
    try:
        sock = connect()
    except OSError:
        if not said_refused:
            emit("tx: could not connect to the audio socket")
        return False
    emit("tx: joined an owned call with audio; speaking the marked stream")
    sock.settimeout(0.2)
    started, sent, timeouts = clock(), 0, 0
    try:
        while not stop():
            due = int((clock() - started + LEAD_S) * RATE / (FRAME_BYTES // 2))
            if sent >= due:
                sleep(0.005)
                continue
            try:
                sock.sendall(marked_stream(sent * (FRAME_BYTES // 2)))
                sent += 1
            except socket.timeout:
                timeouts += 1
                if timeouts > 5:
                    emit("tx: the service is not taking audio")
                    break
            except OSError:
                break
    finally:
        sock.close()
    emit(f"tx: frames_sent={sent} send_timeouts={timeouts}")
    emit("tx: the call's audio ended; waiting for the next one")
    return True


# ----- the fault injection client -----

FLAG = "--i-understand-this-hangs-up-the-call"
CONFIRM = "INJECT"


def inject_usb_fault(argv, *, request=client.request, connect=None, isatty=None, read_line=input, emit=_emit):
    """Ask a service started with fault injection armed to take its USB-class fault path once. Exit code 0 only when
    the service confirmed it fired. Refuses, and sends nothing, without FLAG, off a terminal, without the typed word
    and without an owned call that has audio."""
    isatty = isatty or (lambda: sys.stdin.isatty())
    if list(argv) != [FLAG]:
        emit(f"refused: this hangs up the call in progress and stops the service for good. Give exactly {FLAG}.")
        return 2
    if not isatty():
        emit("refused: run this at a Terminal window; the confirmation is typed.")
        return 1
    try:
        call = owned_call_with_audio(request)
    except client.ServiceDown:
        emit("refused: the service is not running.")
        return 3
    if call is None:
        emit("refused: there is no owned active call with audio. Nothing was sent.")
        return 1
    emit(f"This will take the service's USB fault path now. Type {CONFIRM} and press Return to go ahead.")
    if read_line("> ").strip() != CONFIRM:
        emit("refused: not confirmed. Nothing was sent.")
        return 1
    connect = connect or (lambda: _connect(paths.runtime_dir() / "fault-inject.sock"))
    try:
        sock = connect()
    except OSError:
        emit("refused: the service was not started with fault injection armed (no socket). Nothing was sent.")
        return 1
    try:
        sock.settimeout(5)
        sock.sendall((CONFIRM + "\n").encode())
        reply = sock.recv(100).decode("ascii", "replace").strip()
    except OSError:
        reply = ""
    finally:
        sock.close()
    emit("the service says: " + (reply or "nothing"))
    return 0 if reply == "OK" else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["rx"] and len(argv) == 1:
        return _run(run_rx)
    if argv[:1] == ["tx"] and len(argv) == 1:
        return _run(run_tx)
    if argv[:1] == ["inject-usb-fault"]:
        return inject_usb_fault(argv[1:])
    _emit("usage: python -B -m sparephone.linecheck rx | tx | inject-usb-fault " + FLAG)
    return 2


def _run(fn):
    try:
        fn()
    except KeyboardInterrupt:
        _emit("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
