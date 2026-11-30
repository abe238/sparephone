"""Design D soak: a hostile fake (GetCalls failures, reordering, late dial
success, hang-ups that do nothing, call streams present before the call is
listed, an unlinked uplink, and the laptop mic feeding the uplink) with the
SAFETY invariant sampled throughout: the service never keeps a call it owns
while the uplink is fed by the mic for longer than the fail-closed bound.
Also: every call_id dials at most once, most calls really reach audio.ready,
and calls a person placed are never hung up. Seeded; temp dirs only."""
import random
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import status as S  # noqa: E402
from sparephone.service import PhoneService  # noqa: E402
from fakes import STRANGER, FakeBackend  # noqa: E402
from test_core import write_cfg  # noqa: E402

FAIL_CLOSED_BOUND = 2.5      # seconds a mic-fed owned call may last before it must be gone
# What the bound measures, and why the test sets its own retry interval: the fake
# ignores 20% of hang-ups (its fixed seed ignores two in a row), and the service
# repeats an ignored hang-up after hangup_retry. With the production 1.0 s, two
# ignored hang-ups alone took 2.0 to 2.3 s of the 2.5 s (measured 2026-11-28: 14
# of 106 mic cases), so a loaded host failed about one run in four with nothing
# wrong in the service. With 0.2 s the same sequence takes about 0.5 s, and the
# bound tests the service's reaction (detect, stop our audio, keep hanging up),
# not the host's scheduling. It is NOT a production guarantee: a link made by
# something else stays on the phone's uplink until a hang-up lands (SERVICE.md).
SOAK_HANGUP_RETRY = 0.2


class TestSoak(unittest.TestCase):
    def test_randomized_calls_keep_the_invariants(self):
        rng = random.Random(7)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            write_cfg(d / "c.toml", calls_per_hour=1000)
            be = FakeBackend()
            be.chaos = {"getcalls_fail": 0.1, "hangup_noop": 0.2}
            svc = PhoneService(be, config_path=d / "c.toml", state_dir=d / "st", state_file=d / "cs.json",
                               call_poll=0.02, dtmf_delay=0.01, dtmf_gap=0.01,
                               hangup_retry=SOAK_HANGUP_RETRY)
            svc.attach_grace = 0.3
            svc.pending_ttl = 0.5
            stop = threading.Event()
            violations, mic_since, mic_cases = [], {}, []
            dials, readies = {}, set()

            def poll():
                while not stop.is_set():
                    try:
                        svc.poll_calls_once()
                    except Exception as e:
                        violations.append(f"poll raised {e!r}")
                    time.sleep(0.02)

            def sample():
                """The invariant, sampled every 10 ms: CONTINUOUS exposure of a call
                the service owns AND the phone still lists. The owned path and the
                graph are read together under the fake's lock, and a sample without
                exposure ends the run of exposure (a call that is already gone, or an
                uplink fed correctly again, is not exposure)."""
                exposed_since, reported = {}, set()
                while not stop.is_set():
                    owned = svc.owned
                    with be.lock:
                        listed = bool(owned) and owned["path"] in be.calls
                        mic = listed and be.graph_state == "mic"
                    if mic:
                        cid = owned["call_id"]
                        mic_since.setdefault(cid, time.monotonic())          # "the mic case occurred"
                        t0 = exposed_since.setdefault(cid, time.monotonic())
                        if time.monotonic() - t0 > FAIL_CLOSED_BOUND and cid not in reported:
                            reported.add(cid)
                            violations.append(f"{cid}: owned call kept with the mic on the uplink")
                    else:
                        exposed_since.clear()
                    time.sleep(0.01)

            real_dial = be.dial

            def counting_dial(number):
                cid = svc.pending_dial[0]
                dials[cid] = dials.get(cid, 0) + 1
                real_dial(number)
            be.dial = counting_dial
            for t in (poll, sample):
                threading.Thread(target=t, daemon=True).start()

            for i in range(24):
                cid = f"soak{i}"
                be.graph_state = "pinned"
                be.dial_delay = rng.choice([0, 0.05, 0.2])
                be.dial_raises = TimeoutError("late") if rng.random() < 0.15 else None
                be.streams_before_call = rng.random() < 0.3
                since = svc.events.latest_seq()
                r = svc.op_dial("owner", cid)
                if rng.random() < 0.3 and r["status"] not in (S.UNAVAILABLE, S.BUSY, S.RATE_LIMITED):
                    # a call_id that was acted on is never acted on again; one refused
                    # before anything happened (call list unreadable) may be retried
                    self.assertEqual(svc.op_dial("owner", cid)["status"], S.DUPLICATE)
                for p in list(be.calls):
                    be.set_state(p, "active")
                if svc.events.wait(["audio.ready"], since=since, timeout=1.5):
                    readies.add(cid)
                kind = rng.random()
                if kind < 0.25 and svc.owned:
                    be.graph_state = "mic"              # the uplink is fed by the laptop mic
                    # The service must end it BY ITSELF: the agent does nothing for
                    # longer than the bound, so a broken fail-closed cannot hide.
                    time.sleep(FAIL_CLOSED_BOUND + 1.0)
                    if be.calls and ("hangup_requested_by_test", cid) not in be.log:
                        mic_cases.append(cid)
                elif kind < 0.35:
                    be.graph_state = "unlinked"
                time.sleep(rng.choice([0.1, 0.3]))
                deadline = time.monotonic() + 12
                while be.calls and time.monotonic() < deadline:
                    if svc.owned:
                        svc.op_hangup()                 # an agent retries until the call is gone
                    time.sleep(0.1)
                if be.calls:
                    violations.append(f"{cid}: call still up 12 s after the scenario (dial {r['status']})")
                    be.calls.clear()
                be.streams_before_call = False
                time.sleep(0.6)

            # A call a person placed on the handset must never be hung up.
            be.graph_state = "pinned"
            hand = be.ring(STRANGER)
            be.set_state(hand, "active")
            time.sleep(0.5)
            if ("hangup", hand) in be.log:
                violations.append("hung up a call a person placed")
            stop.set()

            self.assertGreaterEqual(sum(1 for v in mic_since.values()), 3, "the mic case must really occur")
            self.assertEqual({k: v for k, v in dials.items() if v > 1}, {})
            self.assertGreaterEqual(len(dials), 16, "most scenarios must really dial (some are refused while the call list is unreadable)")
            self.assertGreaterEqual(len(readies), 10, "most calls must really reach audio.ready")
            self.assertEqual(violations, [])
            self.assertEqual(mic_cases, [], "a mic-fed owned call was still up after the bound")


class TestDeadline(unittest.TestCase):
    def test_overrunning_mutating_op_returns_unknown_in_time(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            write_cfg(d / "c.toml")
            svc = PhoneService(FakeBackend(), config_path=d / "c.toml", state_dir=d / "st",
                               state_file=d / "cs.json")
            from sparephone import service as service_mod
            old = dict(service_mod.BUDGET)
            service_mod.BUDGET["hangup"] = -2.5             # limit becomes 0.5 s
            svc.op_hangup = lambda call_id=None: (time.sleep(3), S.result(S.OK))[1]
            try:
                t = time.monotonic()
                r = svc.dispatch({"op": "hangup"})
                self.assertEqual(r["status"], S.UNKNOWN)
                self.assertLess(time.monotonic() - t, 2)
            finally:
                service_mod.BUDGET.update(old)


if __name__ == "__main__":
    unittest.main()
