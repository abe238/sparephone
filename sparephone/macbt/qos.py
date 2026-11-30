"""Scheduling class for the threads that pace and pump call audio (macOS), standard library only.

`set_audio_qos()` asks for QOS_CLASS_USER_INTERACTIVE for the CALLING THREAD through
pthread_set_qos_class_self_np, loaded with ctypes. It is best effort: a failure is logged once with fixed text and
counted, never raised. It is applied only to the audio threads (the two socket threads, the receive pump and the
pacing task's thread), never to the whole process. `status()` says whether it took effect. Nothing here touches
call audio.
"""
import ctypes
import logging
import sys
import threading

log = logging.getLogger("sparephone.macbt")

QOS_CLASS_USER_INTERACTIVE = 0x21
FAILED_TEXT = "call audio thread priority could not be raised"

_lock = threading.Lock()
_counts = {"requested": 0, "applied": 0, "failed": 0, "unsupported": 0}
_logged = False
_setter = None


def _default_setter():
    """The libc function, or None off macOS. Loaded once."""
    global _setter
    if _setter is None:
        if sys.platform != "darwin":
            return None
        fn = ctypes.CDLL(None, use_errno=True).pthread_set_qos_class_self_np
        fn.argtypes = (ctypes.c_uint, ctypes.c_int)
        fn.restype = ctypes.c_int
        _setter = fn
    return _setter


def set_audio_qos(setter=None):
    """Raise the calling thread. True when the system accepted it. `setter(qos_class, relative_priority)` is
    injectable for tests; it returns 0 on success."""
    global _logged
    with _lock:
        _counts["requested"] += 1
    try:
        fn = setter or _default_setter()
    except Exception:
        fn = None
        failed = True
    else:
        failed = False
    if fn is None and not failed:
        with _lock:
            _counts["unsupported"] += 1
        return False
    try:
        ok = (not failed) and fn(QOS_CLASS_USER_INTERACTIVE, 0) == 0
    except Exception:
        ok = False
    with _lock:
        if ok:
            _counts["applied"] += 1
            return True
        _counts["failed"] += 1
        first, _logged = not _logged, True
    if first:
        log.warning(FAILED_TEXT)
    return False


def status():
    with _lock:
        counts = dict(_counts)
    counts["effective"] = counts["applied"] > 0 and counts["failed"] == 0
    return counts


def _reset_for_tests():
    global _logged
    with _lock:
        for key in _counts:
            _counts[key] = 0
        _logged = False
