"""sparephone.linecheck: the plain line-check tools and the guarded fault-injection client (work package 7).
No sockets to a real service, no audio device, no file. Run with: python3 -B -m unittest tests.unit.test_macbt_linecheck
"""
import array
import ast
import math
import random
import re
import socket
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import linecheck as L  # noqa: E402

FRAME = L.FRAME_BYTES


def pcm(f1, f2=None, n=1600, amp=3000):
    return array.array("h", [int(amp * (math.sin(2 * math.pi * f1 * i / 16000) +
                                        (math.sin(2 * math.pi * f2 * i / 16000) if f2 else 0))) for i in range(n)])


KEYS = {"1": (697, 1209), "2": (697, 1336), "3": (697, 1477), "4": (770, 1209), "5": (770, 1336), "6": (770, 1477),
        "7": (852, 1209), "8": (852, 1336), "9": (852, 1477), "*": (941, 1209), "0": (941, 1336), "#": (941, 1477),
        "A": (697, 1633), "D": (941, 1633)}


class DetectorTests(unittest.TestCase):
    def test_every_digit_is_decoded(self):
        for key, (r, c) in KEYS.items():
            with self.subTest(key=key):
                self.assertEqual(L.detect_keypad(pcm(r, c)), key)

    def test_a_single_tone_noise_silence_and_a_low_tone_decode_nothing(self):
        rng = random.Random(1)
        for name, samples in (("1 kHz", pcm(1000, amp=8000)), ("200 Hz", pcm(200)), ("silence", array.array("h", [0] * 1600)),
                              ("noise", array.array("h", [rng.randint(-8000, 8000) for _ in range(1600)]))):
            with self.subTest(name=name):
                self.assertIsNone(L.detect_keypad(samples))

    def test_two_row_tones_are_not_a_digit(self):
        self.assertIsNone(L.detect_keypad(pcm(697, 852)))


class FakeSock:
    def __init__(self, chunks):
        self.chunks, self.closed, self.sent = list(chunks), False, bytearray()

    def recv(self, n):
        if not self.chunks:
            return b""
        return self.chunks.pop(0)

    def settimeout(self, t):
        pass

    def sendall(self, data):
        self.sent += data

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        self.t += 0.02
        return self.t


SAFE = [re.compile(p) for p in (
    r"^rx: (joined an owned call with audio|the call's audio ended; waiting for the next one|could not connect.*)$",
    r"^(final )?rx frames=\d+ expected=\d+ ratio=[\d.]+ longest_gap_ms=\d+ peak=\d+$",
    r"^(final )?rx windows=\d+ voiced=\d+ first_voiced=(none|[\d.]+ s)$",
    r"^(final )?rx keypad pattern=(none|match|other)$",
    r"^rx: the session's pass line is: .*$")]


def far_side():
    """1 s of voiced tone, then the keypad 7 3 9 1 with 100 ms gaps, then 1 s of tone."""
    parts = [pcm(500, amp=6000, n=16000)]
    for key in "7391":
        parts.append(pcm(*KEYS[key], n=3200))
        parts.append(array.array("h", [0] * 1600))
    parts.append(pcm(500, amp=6000, n=16000))
    samples = array.array("h")
    for p in parts:
        samples.extend(p)
    data = samples.tobytes()
    return [data[i:i + FRAME] for i in range(0, len(data) - FRAME + 1, FRAME)]


class RxTests(unittest.TestCase):
    def run_rx(self, frames):
        out, sock = [], FakeSock(frames)
        status = {"call": {"state": "active", "audio": True}}
        calls = {"n": 0}

        def request(op, args=None, timeout=5):
            calls["n"] += 1
            return status

        L.run_rx(request=request, connect=lambda: sock, clock=Clock(), emit=out.append, sleep=lambda s: None,
                 stop=lambda: calls["n"] > 1 and sock.closed, report_every_s=1.0)
        return out, sock

    def test_it_reports_counts_times_and_the_decoded_keypad_digits_and_nothing_else(self):
        out, sock = self.run_rx(far_side())
        self.assertTrue(sock.closed)
        final = [l for l in out if l.startswith("final ")]
        self.assertTrue(any(l.endswith("pattern=match") for l in final), final)
        self.assertFalse(any("7391" in l for l in out), "the digits themselves are never printed")
        self.assertTrue(any("first_voiced=0.0" in l or "first_voiced=0.1" in l for l in final), final)
        for line in out:
            self.assertTrue(any(p.match(line) for p in SAFE), line)

    def test_a_pin_typed_on_a_later_call_is_never_printed_and_reads_other(self):
        stats = L.RxStats(0.0)
        for digit in "4826":
            for d in (digit, None):
                w = L.Window(pcm(500, amp=6000, n=1600).tobytes())
                w.digit = d
                stats.window_done(w, 0.1)
        text = "\n".join(stats.lines(1.0))
        self.assertIn("pattern=other", text)
        self.assertNotIn("4826", text)

    def test_the_tool_keeps_no_samples_and_stores_nothing(self):
        stats = L.RxStats(0.0)
        window = L.Window(pcm(500, amp=6000, n=1600).tobytes())
        stats.window_done(window, 0.1)
        for name in ("peak", "rms", "voiced", "digit"):
            self.assertIsInstance(getattr(window, name), (int, float, bool, type(None)))
        self.assertFalse(hasattr(window, "__dict__"))
        for value in vars(stats).values():
            self.assertIsInstance(value, (int, float, list, type(None), str))
            if isinstance(value, list):
                self.assertTrue(all(isinstance(v, str) and len(v) == 1 for v in value))

    def test_the_same_key_held_across_two_windows_is_one_digit_and_a_pause_allows_a_repeat(self):
        stats = L.RxStats(0.0)
        for digit in ("5", "5", None, "5"):
            w = L.Window(bytes(3200))
            w.digit = digit
            stats.window_done(w, 0.1)
        self.assertEqual(stats.digits, ["5", "5"])

    def test_an_idle_service_is_polled_not_joined(self):
        out, slept = [], []
        polls = {"n": 0}

        def request(op, args=None, timeout=5):
            polls["n"] += 1
            return {"call": None}

        L.run_rx(request=request, connect=lambda: self.fail("no call: no connect"), clock=Clock(), emit=out.append,
                 sleep=slept.append, stop=lambda: polls["n"] >= 3)
        self.assertEqual(out, [])
        self.assertEqual(len(slept), 3)


class FlapTests(unittest.TestCase):
    """Hardware 2026-11-29: after a call ended the service kept reporting it active with audio for a while and the tools
    looped joined / could not connect / ended, 24 times. Each line may appear once per call; otherwise back off quietly."""
    STATUS = {"call": {"state": "active", "audio": True, "call_id": 7}}

    def drive(self, which, status, connect, polls=30):
        out, slept, n = [], [], {"n": 0}

        def request(op, args=None, timeout=5):
            n["n"] += 1
            return status(n["n"]) if callable(status) else status

        fn = L.run_rx if which == "rx" else L.run_tx
        kw = dict(request=request, connect=connect, clock=Clock(), emit=out.append, sleep=slept.append,
                  stop=lambda: n["n"] >= polls)
        fn(**kw)
        return out, slept

    def test_a_refused_socket_says_so_once_and_backs_off(self):
        for which in ("rx", "tx"):
            with self.subTest(which=which):
                out, slept = self.drive(which, self.STATUS, lambda: (_ for _ in ()).throw(ConnectionRefusedError()))
                self.assertEqual([l for l in out if "could not connect" in l], [f"{which}: could not connect to the audio socket"])
                self.assertFalse([l for l in out if "joined" in l or "ended" in l], out)
                self.assertGreaterEqual(len(slept), 25, "every refused poll waits instead of spinning")

    def test_a_finished_call_that_the_service_still_lists_is_not_joined_again(self):
        socks = []

        def connect():
            socks.append(FakeSock([]))
            return socks[-1]
        out, slept = self.drive("rx", self.STATUS, connect)
        self.assertEqual(len(socks), 1)
        self.assertEqual(len([l for l in out if "joined" in l]), 1)
        self.assertEqual(len([l for l in out if "audio ended" in l]), 1)

    def test_a_new_call_is_joined_after_the_old_one_is_gone(self):
        def status(n):
            return {"call": None} if n % 10 == 5 else {"call": {"state": "active", "audio": True, "call_id": (n + 4) // 10}}
        socks = []

        def connect():
            socks.append(FakeSock([]))
            return socks[-1]
        out, _ = self.drive("rx", status, connect, polls=25)
        self.assertEqual(len(socks), 3)
        self.assertEqual(len([l for l in out if "joined" in l]), 3)

    def test_a_service_that_is_down_is_reported_once_per_outage(self):
        def request(op, args=None, timeout=5):
            n["n"] += 1
            raise L.client.ServiceDown("x")
        n, out = {"n": 0}, []
        L.run_rx(request=request, connect=lambda: self.fail("down"), clock=Clock(), emit=out.append, sleep=lambda s: None,
                 stop=lambda: n["n"] >= 10)
        self.assertEqual(len(out), 1, out)

    def test_every_line_is_flushed_so_a_pipe_sees_it_during_the_call(self):
        class Pipe:
            def __init__(self):
                self.written, self.flushed = [], 0

            def write(self, s):
                self.written.append(s)

            def flush(self):
                self.flushed += 1
        pipe = Pipe()
        real = sys.stdout
        sys.stdout = pipe
        try:
            L._emit("rx: a line")
        finally:
            sys.stdout = real
        self.assertEqual((pipe.flushed >= 1, "".join(pipe.written)), (True, "rx: a line\n"))
        import inspect
        for fn in (L.run_rx, L.run_tx):
            self.assertIs(inspect.signature(fn).parameters["emit"].default, L._emit)


class TxTests(unittest.TestCase):
    def test_the_marked_stream_is_a_low_tone_with_three_beeps_every_five_seconds(self):
        def level_at(second):
            a = array.array("h")
            a.frombytes(L.marked_stream(int(second * 16000)))
            return math.sqrt(sum(x * x for x in a) / len(a))

        self.assertGreater(level_at(0.0), 5000)                # a beep
        self.assertLess(level_at(1.0), 3000)                   # the low tone
        self.assertGreater(level_at(5.0), 5000)                # the next period
        self.assertLess(level_at(4.9), 3000)
        a, b = L.marked_stream(0), L.marked_stream(16000 * 5)
        self.assertEqual(a, b, "the pattern repeats exactly every 5 s")

    def test_it_speaks_at_real_time_plus_the_lead_and_counts_what_it_sent(self):
        sock, out = FakeSock([]), []
        now = {"t": 1000.0}
        calls = {"n": 0}

        def request(op, args=None, timeout=5):
            calls["n"] += 1
            return {"call": {"state": "active", "audio": True}}

        def sleep(seconds):
            now["t"] += seconds

        L.run_tx(request=request, connect=lambda: sock, clock=lambda: now["t"], emit=out.append, sleep=sleep,
                 stop=lambda: now["t"] > 1001.0)
        self.assertEqual(len(sock.sent) % FRAME, 0)
        self.assertTrue(any(l.startswith("tx: frames_sent=") for l in out), out)
        self.assertAlmostEqual(len(sock.sent) // FRAME, (1.0 + L.LEAD_S) / 0.02, delta=3)


class InjectTests(unittest.TestCase):
    def go(self, argv=(L.FLAG,), tty=True, call=True, typed="INJECT", sock=None):
        out, connected = [], []
        reply = {"call": {"state": "active", "audio": True}} if call else {"call": None}
        code = L.inject_usb_fault(list(argv), request=lambda op, args=None, timeout=5: reply,
                                  connect=lambda: connected.append(1) or (sock if sock is not None else self.fail("no connect")),
                                  isatty=lambda: tty, read_line=lambda prompt: typed, emit=out.append)
        return code, out, connected

    def test_without_the_flag_nothing_is_sent_and_nothing_is_asked(self):
        for argv in ((), ("--yes",), (L.FLAG, "extra")):
            with self.subTest(argv=argv):
                code, out, connected = self.go(argv=argv)
                self.assertEqual((code, connected), (2, []))

    def test_off_a_terminal_it_refuses(self):
        self.assertEqual(self.go(tty=False)[0], 1)

    def test_without_an_owned_call_with_audio_it_refuses(self):
        code, out, connected = self.go(call=False)
        self.assertEqual((code, connected), (1, []))
        self.assertTrue(any("no owned active call" in l for l in out))

    def test_a_wrong_typed_word_refuses(self):
        code, out, connected = self.go(typed="yes")
        self.assertEqual((code, connected), (1, []))

    def test_an_unarmed_service_has_no_socket_and_nothing_is_sent(self):
        out = []
        code = L.inject_usb_fault([L.FLAG], request=lambda *a, **k: {"call": {"state": "active", "audio": True}},
                                  connect=lambda: (_ for _ in ()).throw(FileNotFoundError()), isatty=lambda: True,
                                  read_line=lambda p: "INJECT", emit=out.append)
        self.assertEqual(code, 1)
        self.assertTrue(any("not started with fault injection armed" in l for l in out))

    def test_the_confirmed_path_sends_the_typed_word_once_and_reports_the_reply(self):
        class Reply(FakeSock):
            def recv(self, n):
                return b"OK\n"
        sock = Reply([])
        code, out, connected = self.go(sock=sock)
        self.assertEqual((code, bytes(sock.sent), len(connected)), (0, b"INJECT\n", 1))
        self.assertTrue(sock.closed)


class SourceScanTests(unittest.TestCase):
    BANNED_MODULES = {"os", "io", "pathlib", "tempfile", "wave", "shutil", "pickle", "sqlite3", "mmap", "glob", "logging"}
    BANNED_CALLS = {"open", "write", "writelines", "dump", "dumps", "save", "tofile", "write_bytes", "mkstemp"}

    def test_the_tools_never_touch_a_file_or_a_log(self):
        tree = ast.parse((ROOT / "sparephone" / "linecheck.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse({a.name.split(".")[0] for a in node.names} & self.BANNED_MODULES)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn((node.module or "").split(".")[0], self.BANNED_MODULES)
            elif isinstance(node, ast.Call):
                fn = node.func
                self.assertNotIn(fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", ""), self.BANNED_CALLS)


if __name__ == "__main__":
    unittest.main()
