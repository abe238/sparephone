"""sparephoned: the long-lived service. Logs go to stderr (the journal)."""
import logging
import os
import signal
import sys
import threading

from . import envcompat, guard, paths
from .server import ControlServer, SingleInstance
from .service import PhoneService


def _backend_name(environ=None):
    """SPAREPHONE_BACKEND (or its earlier spelling, with legacy support): "dbus" (Linux default), "bumble" (macOS default) or "sim" (the SIMULATED phone: never a
    default, only when asked for by exactly that name, and only with its own runtime, config and state paths)."""
    environ = os.environ if environ is None else environ
    name = envcompat.get("BACKEND", environ) or ("bumble" if sys.platform == "darwin" else "dbus")
    if name not in ("dbus", "bumble", "sim"):
        raise ValueError(f'SPAREPHONE_BACKEND must be "dbus", "bumble" or "sim", not {name!r}')
    if name == "sim":
        from .backend_sim import require_isolation
        require_isolation(environ)
    return name


def _make_backend(name):
    """Imported lazily: macOS never imports dbus or gi, Linux never imports the Mac backend unless asked."""
    if name == "sim":
        from .backend_sim import for_daemon
        return for_daemon()
    if name == "bumble":
        from .backend_bumble import BumbleBackend
        # The daemon only says it may arm. The backend itself still requires the arming variable and refuses
        # under a test block; without them it stays NO_TRANSPORT and opens nothing.
        return BumbleBackend(arm_usb=True)
    from .backend_dbus import DBusBackend
    return DBusBackend()


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(levelname)s %(message)s")
    log = logging.getLogger("sparephone")
    try:
        backend_name = _backend_name()
    except ValueError as e:
        log.error("%s", e)
        return 1
    paths.ensure_private_dir(paths.runtime_dir())
    lock = SingleInstance(paths.lock_file())
    if not lock.acquire():
        log.error("another sparephoned is running")
        return 1
    # A daemon started under an earlier name holds a lock of that name (possibly in the old runtime folder): not ours to share.
    if paths.held_locks(exclude=paths.lock_file()):
        lock.release()
        log.error("another sparephoned is running (it holds a lock under the old name)")
        return 1
    try:
        for a in (guard.cleanup() if backend_name != "sim" else []):   # the guard touches real PulseAudio state
            log.info("startup cleanup: %s", a)
    except Exception as e:                  # never crash-loop on cleanup
        log.error("startup cleanup failed: %s", type(e).__name__)

    backend = _make_backend(backend_name)
    svc = PhoneService(backend)
    svc.start()
    if backend_name == "dbus":              # logind: Linux only, never for the Mac or the simulated phone
        from . import keep_awake
        svc.keep_awake = keep_awake.KeepAwake(lambda: svc.config().keep_awake,
                                              keep_awake.logind_inhibit, keep_awake.read_on_mains)
        svc.keep_awake.start()
    srv = ControlServer(svc)
    srv.serve_in_thread()
    log.info("sparephoned listening on %s", paths.control_socket())

    done = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: done.set())
    done.wait()
    log.info("stopping")
    srv.shutdown()
    svc.shutdown()          # hangs up a call we own, stops audio
    if svc.keep_awake:
        svc.keep_awake.close()              # the process exit would release it too
    backend.close()
    logging.shutdown()
    # ExecStopPost runs the guard. Exit hard so interpreter teardown cannot race
    # libdbus (that race segfaulted on stop).
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
