"""The native pacer (native/pacer, the internal project notes (not published)) behind the same interface as `pacer.PythonPacer`.

This file loads a prebuilt library with ctypes if one is present and valid. It never downloads one and never
builds one, at import time or any other time. When the library is missing, was built for a different ABI, fails
its hash file or cannot load, `available()` is False and `unavailable_reason()` says why (fixed text, no path
from the phone, no audio). The caller then keeps the Python pacer.

Where the library is looked for, in order: the file named by `SPAREPHONE_NATIVE_PACER_LIB`, then
`<repo>/native/build/libsparephone_pacer.dylib`. If `<library>.sha256` sits beside it, the library's SHA-256
must match it (a guard against a damaged or swapped file, not against an attacker who can write both).

Call audio is handled only inside `NativePacer`'s methods, which touch no file, log or socket.

GIL: the library is opened with `ctypes.PyDLL`, which KEEPS the GIL during a call. With `ctypes.CDLL` (which releases it)
every call has to win the GIL back afterwards, and while another Python thread is busy that costs up to the 5 ms
switch interval: measured on a development machine, 738 us per tick against 12 us for the Python pacer under a
garbage-collection-heavy thread. Calls are microseconds (one slice of at most 4,096 bytes), so holding the GIL is
the right trade. `SPAREPHONE_NATIVE_PACER_GIL=release` selects CDLL for the benchmark only.

Handle lifetime: the native handle is freed in `__del__`, never in `close()`, so a call racing a `close()` can
never touch freed memory (`close()` only marks the native state closed and drops its audio).
"""
import ctypes
import hashlib
import threading
from pathlib import Path

from .. import envcompat
from . import pacer as _pacer

EXPECTED_ABI = 0x0001_0001
LIB_NAME = "libsparephone_pacer.dylib"
ENV_LIB = "SPAREPHONE_NATIVE_PACER_LIB"
ENV_GIL = "SPAREPHONE_NATIVE_PACER_GIL"
MAX_FEED = 1 << 20                  # the library refuses a longer single feed; the wrapper slices
MAX_UNITS = 20
_SLICE = 4096                       # bytes handed to the native side per downlink call: bounds a lock hold and the buffer
_DOWN_OUT = ((639 + 4 * (_SLICE // 2)) // 640 + 1) * 640


class NativeUnavailable(RuntimeError):
    """The native library cannot be used; the message is fixed text."""


class _Counters(ctypes.Structure):
    _fields_ = [("tx_units", ctypes.c_uint64), ("tx_silence_units", ctypes.c_uint64),
                ("tx_underruns", ctypes.c_uint64), ("tx_dropped_bytes", ctypes.c_uint64),
                ("tx_flushed_bytes", ctypes.c_uint64), ("tx_stale_bytes", ctypes.c_uint64),
                ("tx_flushes", ctypes.c_uint64), ("tx_queued_bytes", ctypes.c_uint64),
                ("out_empty", ctypes.c_uint64), ("rx_frames_out", ctypes.c_uint64),
                ("tx_primes", ctypes.c_uint64), ("out_backlog_max_ms", ctypes.c_double)]


_lock = threading.Lock()
_state = {"tried": False, "lib": None, "reason": "not tried"}


def _default_path():
    return Path(__file__).resolve().parents[2] / "native" / "build" / LIB_NAME


def _load(path):
    try:
        if not path.is_file():
            return None, "library not found"
        sidecar = path.with_name(path.name + ".sha256")
        if sidecar.is_file():
            want = sidecar.read_text().split()[0].lower()
            if hashlib.sha256(path.read_bytes()).hexdigest() != want:
                return None, "library does not match its hash file"
        loader = ctypes.CDLL if envcompat.get("NATIVE_PACER_GIL") == "release" else ctypes.PyDLL      # see the GIL note above
        lib = loader(str(path))
        lib.pa_abi_version.restype = ctypes.c_uint32
        if lib.pa_abi_version() != EXPECTED_ABI:
            return None, "library has a different ABI version"
        lib.pa_counters_size.restype = ctypes.c_uint32
        if lib.pa_counters_size() != ctypes.sizeof(_Counters):
            return None, "library counters layout differs"
        lib.pa_ring_cap_bytes.restype = ctypes.c_uint32
        lib.pa_tap.restype = ctypes.c_double
        lib.pa_tap.argtypes = [ctypes.c_uint32]
        vp = ctypes.c_void_p
        lib.pa_new.restype = vp
        lib.pa_new.argtypes = [ctypes.c_uint32, ctypes.c_double, ctypes.c_double]
        lib.pa_free.restype = None
        lib.pa_free.argtypes = [vp]
        lib.pa_generation.argtypes = [vp, ctypes.POINTER(ctypes.c_uint64)]
        lib.pa_feed_uplink.argtypes = [vp, ctypes.c_uint64, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_double]
        lib.pa_pull_uplink.argtypes = [vp, ctypes.c_double, ctypes.c_double, ctypes.c_void_p, ctypes.c_size_t,
                                       ctypes.POINTER(ctypes.c_uint32)]
        lib.pa_flush_uplink.argtypes = [vp, ctypes.POINTER(ctypes.c_double)]
        lib.pa_feed_downlink.argtypes = [vp, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
                                         ctypes.POINTER(ctypes.c_size_t)]
        lib.pa_reset_downlink.argtypes = [vp]
        lib.pa_counters.argtypes = [vp, ctypes.POINTER(_Counters)]
        lib.pa_close.argtypes = [vp]
        for name in ("pa_generation", "pa_feed_uplink", "pa_pull_uplink", "pa_flush_uplink", "pa_feed_downlink",
                     "pa_reset_downlink", "pa_counters", "pa_close"):
            getattr(lib, name).restype = ctypes.c_int32
        return lib, ""
    except (OSError, ValueError, AttributeError, IndexError):
        return None, "library could not be loaded"


def _library():
    with _lock:
        if not _state["tried"]:
            _state["tried"] = True
            override = envcompat.get("NATIVE_PACER_LIB")
            _state["lib"], _state["reason"] = _load(Path(override) if override else _default_path())
        return _state["lib"]


def available():
    return _library() is not None


def unavailable_reason():
    """Fixed text saying why the native pacer cannot be used; empty when it can."""
    _library()
    return _state["reason"]


def _reset_for_tests():
    with _lock:
        _state.update(tried=False, lib=None, reason="not tried")


def native_taps():
    """The eight filter taps the library computed (for the bit-exactness test)."""
    lib = _library()
    if lib is None:
        raise NativeUnavailable(unavailable_reason())
    return tuple(lib.pa_tap(i) for i in range(8))


def _check(code):
    if code == -4:                      # ERR_ARG: a time or backlog that is not finite, the same error the Python pacer raises
        raise ValueError("a time or backlog must be a finite number")
    if code < 0:
        raise RuntimeError(f"native pacer error {code}")


class NativePacer:
    """The interface of the internal project notes (not published), implemented by the Rust library."""

    name = "native"

    def __init__(self, *, unit_bytes=_pacer.UNIT_BYTES, target_ms=_pacer.TARGET_MS, budget_ms=_pacer.BUDGET_MS):
        lib = _library()
        if lib is None:
            raise NativeUnavailable(unavailable_reason())
        handle = lib.pa_new(unit_bytes, target_ms, budget_ms)
        if not handle:
            raise ValueError("invalid native pacer parameters")
        self._lib, self._h = lib, ctypes.c_void_p(handle)
        self.unit_bytes = unit_bytes
        self.unit_ms = unit_bytes / _pacer.BYTES_PER_MS
        self.target_ms, self.budget_ms = target_ms, budget_ms
        self._up_buf = ctypes.create_string_buffer(MAX_UNITS * unit_bytes)       # pacing thread only
        self._down_buf = ctypes.create_string_buffer(_DOWN_OUT)                   # receive thread only

    def __del__(self):
        h, self._h = getattr(self, "_h", None), None
        if h is not None and h.value:
            self._lib.pa_free(h)

    # ---- uplink

    def generation(self):
        out = ctypes.c_uint64()
        _check(self._lib.pa_generation(self._h, ctypes.byref(out)))
        return out.value

    def feed_uplink(self, generation, pcm16k, now):
        data = pcm16k if isinstance(pcm16k, bytes) else bytes(pcm16k)
        accepted = True
        for i in range(0, max(len(data), 1), MAX_FEED):
            chunk = data[i:i + MAX_FEED]
            rc = self._lib.pa_feed_uplink(self._h, generation, chunk, len(chunk), float(now))
            _check(rc)
            if rc != 1:
                return False
        return accepted

    def pull_uplink(self, now, outstanding_ms):
        count = ctypes.c_uint32()
        _check(self._lib.pa_pull_uplink(self._h, float(now), float(outstanding_ms), self._up_buf,
                                        len(self._up_buf), ctypes.byref(count)))
        view, u = memoryview(self._up_buf), self.unit_bytes
        return [bytes(view[i * u:(i + 1) * u]) for i in range(count.value)]

    def flush_uplink(self):
        out = ctypes.c_double()
        _check(self._lib.pa_flush_uplink(self._h, ctypes.byref(out)))
        return out.value

    # ---- downlink

    def feed_downlink(self, pcm8k):
        data = pcm8k if isinstance(pcm8k, bytes) else bytes(pcm8k)
        frames, written = [], ctypes.c_size_t()
        view = memoryview(self._down_buf)
        for i in range(0, max(len(data), 1), _SLICE):
            chunk = data[i:i + _SLICE]
            _check(self._lib.pa_feed_downlink(self._h, chunk, len(chunk), self._down_buf, len(self._down_buf),
                                              ctypes.byref(written)))
            frames += [bytes(view[o:o + 640]) for o in range(0, written.value, 640)]
        return frames

    def reset_downlink(self):
        _check(self._lib.pa_reset_downlink(self._h))

    # ---- bookkeeping

    def counters(self):
        c = _Counters()
        _check(self._lib.pa_counters(self._h, ctypes.byref(c)))
        return {"tx_units": c.tx_units, "tx_silence_units": c.tx_silence_units, "tx_underruns": c.tx_underruns,
                "tx_dropped_s": c.tx_dropped_bytes / 16000, "tx_flushed_s": c.tx_flushed_bytes / 16000,
                "tx_stale_bytes": c.tx_stale_bytes, "tx_flushes": c.tx_flushes,
                "tx_queued_s": c.tx_queued_bytes / 16000, "out_empty": c.out_empty,
                "out_backlog_max_ms": c.out_backlog_max_ms, "rx_frames_out": c.rx_frames_out,
                "tx_primes": c.tx_primes}

    def close(self):
        _check(self._lib.pa_close(self._h))


def register(registry=None):
    """Add "native" to a pacer registry (default `pacer.REGISTRY`) when the library is usable. Returns whether it is."""
    if not available():
        return False
    (_pacer.REGISTRY if registry is None else registry)["native"] = NativePacer
    return True
