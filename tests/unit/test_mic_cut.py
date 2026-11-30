"""The microphone rule: at a routing violation on a call
the service owns, the far side must stop hearing the room. Part (a) deletes
foreign links into the phone's uplink, part (c) repeats the hang-up, part (b)
mutes only on proof that the call is the service's own.
Fake backend only; numbers are fictional (555); temp dirs only."""
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import status as S  # noqa: E402
from fakes import STRANGER, FakeBackend  # noqa: E402
from test_core import ServiceCase, write_cfg  # noqa: E402


class CutCase(ServiceCase):
    def active_call(self, cid="c1"):
        since = self.svc.events.latest_seq()
        self.assertEqual(self.svc.op_dial("owner", cid)["status"], S.OK)
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=since, timeout=3))
        return path

    def by_hand(self):
        """Stop the background poller: the test drives each poll itself."""
        self.stopping = True
        self.poller.join()

    def poll_until(self, cond, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not cond():
            self.svc.poll_calls_once()
            time.sleep(0.02)
        return cond()

    def land_hangups(self, path):
        self.be.hangup_noop = False
        self.assertTrue(self.poll_until(lambda: path not in self.be.calls and not self.svc.owned))

    def cut(self):
        return self.svc.op_status()["routing"]["uplink_cut"]

    def names(self, *wanted):
        return [e for e in self.be.log if e[0] in wanted]


class TestForeignLinks(CutCase):
    """Part (a): every poll while a call of ours is up, a link into the uplink
    that is not ours is deleted."""

    def test_a_foreign_link_is_removed_within_one_poll_with_the_call_still_listed(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        link = self.be.foreign_links[0]
        self.svc.poll_calls_once()
        self.assertEqual(self.be.removed_links, [link])
        self.assertEqual(self.be.foreign_links, [])
        self.assertIn(path, self.be.calls)
        self.assertEqual(self.cut()["foreign_links_removed"], 1)
        self.land_hangups(path)

    def test_a_link_that_reappears_is_removed_again_and_counted(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.mic_relinks = True
        self.be.graph_state = "mic"
        for _ in range(4):
            self.svc.poll_calls_once()
        self.assertEqual(len(self.be.removed_links), 4)
        self.assertEqual(len(set(self.be.removed_links)), 4)
        self.assertEqual(self.cut()["foreign_links_removed"], 4)
        self.be.mic_relinks = False
        self.land_hangups(path)

    def test_it_works_while_the_call_list_cannot_be_read(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.calls_fail = True
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertEqual(len(self.be.removed_links), 1)
        self.be.calls_fail = False
        self.land_hangups(path)

    def test_no_call_of_ours_means_nothing_is_touched(self):
        """A person's call on the handset: a link into its audio is not ours to delete."""
        write_cfg(self.cfg, inbound_answer='"any"')
        self.by_hand()
        path = self.be.ring(STRANGER)
        self.be.set_state(path, "active")
        self.svc.poll_calls_once()
        self.be.graph_state = "mic"
        for _ in range(3):
            self.svc.poll_calls_once()
        self.assertIsNone(self.svc.owned)
        self.assertEqual(self.names("uplink_remove_foreign"), [])
        self.assertEqual(self.be.removed_links, [])

    def test_the_backend_is_not_asked_when_the_report_shows_no_foreign_link(self):
        self.active_call()
        self.by_hand()
        for _ in range(3):
            self.svc.poll_calls_once()
        self.assertEqual(self.names("uplink_remove_foreign"), [])
        self.assertEqual(self.cut()["foreign_links_removed"], 0)
        self.assertEqual(self.cut()["links"], "clean")
        self.svc.op_hangup()

    def test_an_unreadable_graph_changes_nothing_and_is_reported(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        self.be.graph_unreadable = True
        self.svc.poll_calls_once()
        self.assertEqual(self.names("uplink_remove_foreign"), [])
        self.assertEqual(self.be.removed_links, [])
        self.assertEqual(self.cut()["links"], "unreadable")
        self.be.graph_unreadable = False
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["links"], "removed")
        self.assertEqual(self.cut()["foreign_links_removed"], 1)
        self.land_hangups(path)

    def test_a_removal_whose_own_read_fails_is_reported_and_not_counted(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        real = self.be.uplink_remove_foreign
        self.be.uplink_remove_foreign = lambda: (self.be.log.append(("uplink_remove_foreign",)),
                                                 {"read": False, "found": 0, "removed": 0})[1]
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["links"], "unreadable")
        self.assertEqual(self.cut()["foreign_links_removed"], 0)
        self.be.uplink_remove_foreign = real
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["foreign_links_removed"], 1)
        self.land_hangups(path)

    def test_a_removal_that_fails_is_not_counted_and_is_tried_again_every_poll(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.remove_fails = True
        self.be.graph_state = "mic"
        for _ in range(3):
            self.svc.poll_calls_once()
        self.assertEqual(len(self.names("uplink_remove_foreign")), 3)
        self.assertEqual(self.cut()["foreign_links_removed"], 0)
        self.assertEqual(self.cut()["links"], "found_not_removed")
        self.be.remove_fails = False
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["foreign_links_removed"], 1)
        self.land_hangups(path)

    def test_the_violation_still_fails_the_call_closed(self):
        """(a) is in addition to the fail-closed hang-up, never instead of it."""
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertTrue(self.poll_until(lambda: ("hangup", path) in self.be.log))
        self.assertTrue(self.svc.owned.get("failing"))
        self.land_hangups(path)

    def test_the_service_never_creates_a_link_to_the_uplink(self):
        """Never the reverse: the only graph-changing calls the service makes on
        the uplink are removals."""
        path = self.active_call()
        self.by_hand()
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertEqual({e[0] for e in self.be.log if e[0].startswith("uplink_")} - {"uplink_probe"},
                         {"uplink_remove_foreign", "uplink_set_mute"})      # no call that makes a link exists
        self.land_hangups(path)


class TestHangupRepeat(CutCase):
    """Part (c): after a fail-closed hang-up, if our call is still listed 0.3 s
    later, hang up once more. Only for a call we own; one repeat."""

    def watch_hangups(self):
        times = []
        real = self.be.hangup

        def timed(path):
            times.append((time.monotonic(), path))
            return real(path)
        self.be.hangup = timed
        return times

    def violate(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True                 # the phone ignores the hang-up
        times = self.watch_hangups()
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()                 # fail-closed starts the hang-up thread
        deadline = time.monotonic() + 3
        while not times and time.monotonic() < deadline:
            time.sleep(0.005)
        return path, times

    def test_a_second_hangup_follows_after_0_3_s_when_the_call_is_still_listed(self):
        path, times = self.violate()
        self.assertTrue(self.poll_until(lambda: len(times) >= 2, timeout=3))
        gap = times[1][0] - times[0][0]
        self.assertGreaterEqual(gap, 0.25)
        self.assertLess(gap, 0.9)
        self.assertEqual(self.svc.op_status()["routing"]["uplink_cut"]["hangup_repeats"], 1)
        self.land_hangups(path)

    def test_it_is_one_repeat_then_the_normal_retry_cadence(self):
        path, times = self.violate()
        time.sleep(0.9)                            # one send, the repeat, and no more yet
        self.assertEqual(len(times), 2)
        self.assertEqual(self.svc.hangup_repeats, 1)
        self.land_hangups(path)

    def test_no_repeat_when_the_first_hangup_landed(self):
        path = self.active_call()
        self.by_hand()
        times = self.watch_hangups()
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertTrue(self.poll_until(lambda: path not in self.be.calls and not self.svc.owned))
        time.sleep(0.5)
        self.assertEqual(len(times), 1)
        self.assertEqual(self.svc.hangup_repeats, 0)

    def test_never_for_a_call_the_list_now_shows_as_someone_elses(self):
        path, times = self.violate()
        with self.be.lock:
            self.be.calls[path]["number"] = STRANGER      # at that path: a different caller now
        time.sleep(0.8)
        self.assertEqual(len(times), 1)
        self.assertEqual(self.svc.hangup_repeats, 0)

    def test_never_on_an_unreadable_list(self):
        path, times = self.violate()
        self.be.calls_fail = True
        time.sleep(0.8)
        self.assertEqual(len(times), 1)
        self.be.calls_fail = False
        self.land_hangups(path)

    def test_an_ordinary_hangup_has_no_early_repeat(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        times = self.watch_hangups()
        t = __import__("threading").Thread(target=self.svc.op_hangup, daemon=True)
        t.start()
        time.sleep(0.7)
        self.assertEqual(len(times), 1)
        self.be.hangup_noop = False
        t.join(5)

    def test_a_second_failing_thread_for_the_same_call_does_not_repeat_again(self):
        path, times = self.violate()
        self.assertTrue(self.poll_until(lambda: len(times) >= 2, timeout=3))
        self.assertEqual(self.svc.hangup_repeats, 1)
        self.assertEqual(self.svc.hangup_repeat_for, self.svc.owned["call_id"])
        self.land_hangups(path)

    def test_a_later_thread_for_the_same_call_sends_once_with_no_second_early_repeat(self):
        path, times = self.violate()
        self.assertTrue(self.poll_until(lambda: len(times) >= 2, timeout=3))
        cid = self.svc.owned["call_id"]
        before = len(times)
        t = __import__("threading").Thread(target=self.svc._fail_closed_hangup, args=(cid,), daemon=True)
        t.start()
        time.sleep(0.55)                           # an early repeat of the new thread would land inside this
        self.assertEqual(len(times) - before, 1)
        self.land_hangups(path)
        t.join(8)


class MuteCase(CutCase):
    """Part (b). The hang-up does nothing (as when the phone ignores it), so the
    call stays listed and what the far side hears is up to the mute and (a)."""

    def violate(self, pin=False, **flags):
        if pin:
            self.be.pin_node = 777
            self.be.streams_before_call = True
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        for k, v in flags.items():
            setattr(self.be, k, v)
        self.be.remove_fails = True                  # (a) cannot help: the mute is what is tested
        self.be.graph_state = "mic"
        return path

    def record_file(self):
        from sparephone import uplink
        return uplink.record_path(self.svc.state_file)

    def serial(self):
        return self.be.uplink_serial()

    def sent(self, on=None):
        return [e for e in self.be.log if e[0] == "uplink_set_mute" and (on is None or e[2] is on)]

    def finish(self, path):
        self.be.mute_fails = self.be.unmute_fails = self.be.remove_fails = False
        self.be.graph_state = "pinned"
        self.land_hangups(path)


class TestMuteEnter(MuteCase):
    def test_a_proven_call_is_muted_in_one_poll_with_the_call_still_listed(self):
        path = self.violate()
        self.assertTrue(self.be.audible())
        self.svc.poll_calls_once()
        self.assertFalse(self.be.audible())
        self.assertIn(path, self.be.calls)
        self.assertEqual(self.cut()["mute"], "on")
        self.assertEqual(self.cut()["mute_decision"], "muted")
        self.assertIn(self.serial(), self.be.muted_serials)
        self.finish(path)

    def test_the_owner_record_is_on_disk_mode_0600_before_the_mute_is_sent(self):
        path = self.violate()
        seen = {}
        real = self.be.uplink_set_mute

        def spy(serial, on):
            if on:
                f = self.record_file()
                seen["exists"] = f.exists()
                seen["mode"] = os.stat(f).st_mode & 0o777 if f.exists() else None
                seen["serial"] = json.loads(f.read_text())["serial"] if f.exists() else None
            return real(serial, on)
        self.be.uplink_set_mute = spy
        self.svc.poll_calls_once()
        self.assertEqual(seen, {"exists": True, "mode": 0o600, "serial": self.serial()})
        self.finish(path)

    def test_no_record_means_no_mute(self):
        """If the record cannot be written the service does not mute at all."""
        path = self.violate()
        with mock.patch("sparephone.uplink.write_record", side_effect=OSError("disk full")):
            self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.cut()["mute"], "off")
        self.assertIn("record", self.cut()["mute_reason"])
        self.finish(path)

    def not_proven(self, why, path):
        self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [], "nothing may be muted")
        self.assertEqual(self.cut()["mute"], "off")
        self.assertEqual(self.cut()["mute_decision"], "not_proven")
        self.assertIn(why, self.cut()["mute_reason"])
        self.assertFalse(self.record_file().exists())

    def test_a_second_call_listed_in_any_state_is_no_mute(self):
        for state in ("incoming", "waiting", "held"):
            with self.subTest(state=state):
                path = self.violate()
                other = self.be.ring(STRANGER)
                self.be.set_state(other, state)
                self.not_proven("another call", path)
                self.be.drop(other)
                self.be.graph_state = "pinned"
                self.land_hangups(path)
                self.setUp()

    def test_a_persons_active_call_detaches_our_audio_and_nothing_is_muted(self):
        path = self.violate()
        other = self.be.ring(STRANGER)
        self.be.set_state(other, "active")
        for _ in range(3):
            self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.be.muted_serials, set())
        self.be.drop(other)
        self.be.graph_state = "pinned"
        self.be.hangup_noop = False
        self.svc.op_hangup()

    def test_an_unreadable_call_list_is_no_mute(self):
        path = self.violate()
        self.be.calls_fail = True
        self.not_proven("unreadable", path)
        self.be.calls_fail = False
        self.finish(path)

    def test_a_list_that_fails_on_the_second_read_is_no_mute(self):
        path = self.violate()
        self.be.on_graph_read = lambda: setattr(self.be, "calls_fail", True)
        self.not_proven("unreadable", path)
        self.be.on_graph_read = None
        self.be.calls_fail = False
        self.finish(path)

    def test_a_call_that_appears_between_the_two_reads_is_no_mute(self):
        path = self.violate()
        self.be.on_graph_read = lambda: (self.be.ring(STRANGER), setattr(self.be, "on_graph_read", None))
        self.not_proven("another call", path)
        self.finish(path)

    def test_the_decision_never_uses_the_polls_own_earlier_read(self):
        """The poll's list showed only our call; a person's call arrives before the
        decision. The decision's own fresh reads see it."""
        path = self.violate()
        real = self.be.routing_check
        state = {"n": 0}

        def check(call_active=False, handle=None, **kw):     # **kw: the fast path's `early` hook passes through
            state["n"] += 1
            if state["n"] == 1:                       # the poll's own routing read: still only our call
                return real(call_active=call_active, handle=handle, **kw)
            if state["n"] == 2:                       # the decision's read: a person has joined
                self.be.ring(STRANGER)
            return real(call_active=call_active, handle=handle, **kw)
        self.be.routing_check = check
        self.not_proven("another call", path)
        self.finish(path)

    def test_an_uplink_that_is_not_one_named_node_is_no_mute(self):
        path = self.violate(uplink_unidentified=True)
        self.not_proven("uplink node", path)
        self.finish(path)

    def test_an_unreadable_mute_value_is_no_mute(self):
        path = self.violate(mute_unreadable=True)
        self.not_proven("mute value", path)
        self.finish(path)

    def test_an_unreadable_graph_is_no_mute(self):
        path = self.violate(graph_unreadable=True)         # no report, so no violation to act on either
        self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.cut()["mute"], "off")
        self.assertFalse(self.record_file().exists())
        self.be.graph_unreadable = False
        self.finish(path)

    def test_a_person_who_joins_after_the_mute_is_unmuted_at_once(self):
        """Read C: between the second read and the mute a person answered a second call."""
        path = self.violate()
        self.be.on_mute = lambda: (self.be.ring(STRANGER), setattr(self.be, "on_mute", None))
        self.svc.poll_calls_once()
        self.assertEqual([e[2] for e in self.sent()], [True, False])
        self.assertNotIn(self.serial(), self.be.muted_serials)
        self.assertEqual(self.cut()["mute"], "off")
        self.assertFalse(self.record_file().exists())
        self.finish(path)

    def test_a_mute_that_does_not_read_back_is_unmuted_by_the_next_poll(self):
        path = self.violate(readback_fails=True)
        self.svc.poll_calls_once()
        self.assertEqual([e[2] for e in self.sent()], [True, False])
        self.assertNotIn(self.serial(), self.be.muted_serials)
        self.assertFalse(self.record_file().exists())
        self.assertEqual(self.cut()["mute"], "off")
        self.finish(path)

    def test_a_mute_that_never_took_leaves_nothing_behind(self):
        path = self.violate(mute_fails=True)
        self.svc.poll_calls_once()
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "off")
        self.assertFalse(self.record_file().exists())
        self.assertFalse(self.svc.uplink.blocks_new_call())
        self.finish(path)


class TestMuteExits(MuteCase):
    """Every way out of MUTED ends in an unmute or a record that is provably moot."""

    def muted(self, pin=True):
        path = self.violate(pin=pin)
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "on")
        return path

    def cleared(self):
        self.assertEqual(self.cut()["mute"], "off")
        self.assertFalse(self.record_file().exists())
        self.assertFalse(self.be.muted_serials)

    def test_our_call_confirmed_gone_unmutes_a_node_that_outlives_it(self):
        path = self.muted(pin=True)
        self.land_hangups(path)
        self.assertEqual(len(self.sent(False)), 1)
        self.cleared()

    def test_a_node_destroyed_with_the_call_makes_the_record_moot_with_no_command(self):
        path = self.muted(pin=False)
        self.land_hangups(path)
        self.assertEqual(self.sent(False), [])
        self.cleared()

    def test_losing_ownership_unmutes_even_with_the_call_still_listed(self):
        path = self.muted()
        with self.be.lock:
            self.be.calls[path]["number"] = STRANGER      # a different call at our path now
        self.svc.poll_calls_once()
        self.assertEqual(len(self.sent(False)), 1)
        self.assertIn(path, self.be.calls)
        self.cleared()

    def test_a_second_call_appearing_unmutes_in_that_poll(self):
        path = self.muted()
        self.be.ring(STRANGER)
        self.svc.poll_calls_once()
        self.assertEqual(len(self.sent(False)), 1)
        self.cleared()
        self.finish(path)

    def test_a_list_that_cannot_be_read_unmutes_rather_than_hold_what_it_cannot_justify(self):
        path = self.muted()
        self.be.calls_fail = True
        self.svc.poll_calls_once()
        self.assertEqual(len(self.sent(False)), 1)
        self.cleared()
        self.be.calls_fail = False
        self.finish(path)

    def test_service_stop_unmutes(self):
        path = self.muted()
        self.be.hangup_noop = False
        self.svc.shutdown()
        self.assertEqual(len(self.sent(False)), 1)
        self.cleared()

    def test_service_stop_with_an_unmute_that_fails_leaves_the_record_for_the_guard(self):
        path = self.muted()
        self.be.unmute_fails = True
        self.svc.shutdown()
        self.assertTrue(self.record_file().exists())
        self.be.unmute_fails = False

    def test_a_record_found_at_start_is_cleared_before_any_call_is_accepted(self):
        path = self.muted()
        # the process dies here: a new service starts on the same state files
        from sparephone.service import PhoneService
        svc2 = PhoneService(self.be, config_path=self.cfg, state_dir=Path(self.tmp.name) / "state",
                            state_file=self.svc.state_file, dtmf_delay=0.05, dtmf_gap=0.01)
        self.be.hangup_noop = False
        self.be.drop(path)                                 # the call ended while the service was down
        self.be.streams_before_call = True
        self.assertEqual(svc2.uplink.status()["mute"], "clearing")
        svc2._check_routing()
        r = svc2.op_dial("owner", "c9")
        self.assertEqual((r["status"], r["rule"]), (S.UNAVAILABLE, "uplink_muted"))
        svc2.poll_calls_once()
        self.assertEqual(svc2.uplink.status()["mute"], "off")
        self.assertFalse(self.record_file().exists())
        self.assertFalse(self.be.muted_serials)


class TestUnmutePending(MuteCase):
    def stuck(self):
        path = self.muted_node()
        self.be.unmute_fails = True
        self.land_hangups(path)
        return path

    def muted_node(self):
        path = self.violate(pin=True)
        self.svc.poll_calls_once()
        return path

    def test_a_failed_unmute_is_retried_on_every_poll_then_slowly_and_never_gives_up(self):
        self.stuck()
        base = len(self.sent(False))
        for _ in range(30):
            self.svc.poll_calls_once()
        fast = len(self.sent(False)) - base
        self.assertGreaterEqual(fast + base, 20)
        for _ in range(200):
            self.svc.poll_calls_once()
        late = len(self.sent(False))
        self.assertLess(late, base + fast + 30)            # bounded: not one per poll forever
        self.assertGreater(late, base + fast)              # but never given up
        self.be.unmute_fails = False
        for _ in range(25):
            self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "off")

    def test_the_problem_is_surfaced_in_status_after_three_failures(self):
        self.stuck()
        for _ in range(4):
            self.svc.poll_calls_once()
        c = self.cut()
        self.assertEqual(c["mute"], "clearing")
        self.assertGreaterEqual(c["unmute_tries"], 3)
        self.assertIn("unmute", c["problem"])

    def test_dial_and_answer_are_refused_while_our_own_mute_may_be_on_and_clear_by_themselves(self):
        self.stuck()
        self.svc.poll_calls_once()
        r = self.svc.op_dial("owner", "c2")
        self.assertEqual((r["status"], r["rule"]), (S.UNAVAILABLE, "uplink_muted"))
        write_cfg(self.cfg, inbound_answer='"any"')
        ringing = self.be.ring(STRANGER)
        self.svc.poll_calls_once()
        time.sleep(0.4)
        self.svc.poll_calls_once()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r.get("rule")), (S.UNAVAILABLE, "uplink_muted"))
        self.assertEqual(self.be.calls[ringing]["state"], "incoming")        # left ringing for the handset
        self.be.drop(ringing)
        self.be.unmute_fails = False
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "off")
        self.assertNotEqual(self.svc.op_dial("owner", "c3").get("rule"), "uplink_muted")

    def test_a_node_that_goes_away_clears_the_refusal_without_any_unmute(self):
        self.stuck()
        self.assertEqual(self.svc.op_dial("owner", "c2")["rule"], "uplink_muted")
        self.be.streams_before_call = False               # the phone closed its audio link: the node is gone
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "off")
        self.assertFalse(self.record_file().exists())

    def test_an_unreadable_graph_keeps_waiting_and_reports_it(self):
        self.stuck()
        self.be.unmute_fails = False
        self.be.graph_unreadable = True
        for _ in range(3):
            self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "clearing")
        self.assertTrue(self.record_file().exists())
        self.be.graph_unreadable = False
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "off")


class TestReviewProblems(MuteCase):
    """The four problems of the review of pull request 26, as named regressions."""

    def test_problem_1_a_routing_read_that_names_no_uplink_never_drops_the_pending_unmute(self):
        """Our call leaves the list on a poll where the routing report names no
        uplink node (two sinks for a moment) or shows no mute value. The node is
        still there and muted: the mute must be undone, not forgotten."""
        for flag in ("uplink_unidentified", "mute_unreadable"):
            with self.subTest(flag=flag):
                path = self.violate(pin=True)
                self.svc.poll_calls_once()
                self.assertIn(self.serial(), self.be.muted_serials)
                self.be.unmute_fails = True              # the first tries fail, as on a busy bus
                setattr(self.be, flag, True)
                self.be.drop(path)                       # our call leaves the list on this poll
                self.svc.poll_calls_once()
                self.assertTrue(self.record_file().exists(), "the record must survive an unidentified read")
                self.assertIn(self.serial(), self.be.muted_serials)
                self.be.unmute_fails = False
                setattr(self.be, flag, False)
                for _ in range(3):
                    self.svc.poll_calls_once()
                self.assertNotIn(self.serial(), self.be.muted_serials)
                self.assertFalse(self.record_file().exists())
                self.assertEqual(self.cut()["mute"], "off")
                self.setUp()

    def test_problem_2_a_stale_list_never_lets_the_cut_land_on_a_persons_call(self):
        """A person's call was listed as waiting; the list then becomes unreadable
        and the person answers it on the handset (ours goes held, same node)."""
        self.be.pin_node = 777
        self.be.streams_before_call = True
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        other = self.be.ring(STRANGER)
        self.be.set_state(other, "waiting")
        self.svc.poll_calls_once()                       # the last good list holds the person's call
        self.be.calls_fail = True
        self.be.set_state(path, "held")
        self.be.set_state(other, "active")
        self.be.remove_fails = True
        self.be.graph_state = "mic"
        for _ in range(3):
            self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [], "nothing may be muted on a node that carries a person's call")
        self.assertEqual(self.be.muted_serials, set())
        self.assertFalse(self.record_file().exists())
        self.be.calls_fail = False
        self.be.graph_state = "pinned"

    def test_problem_3_a_failed_unmute_never_leaves_the_service_refusing_calls_forever(self):
        path = self.violate(pin=True)
        self.svc.poll_calls_once()
        self.be.unmute_fails = True
        self.land_hangups(path)
        for _ in range(60):
            self.svc.poll_calls_once()
        self.assertEqual(self.svc.op_dial("owner", "c2")["rule"], "uplink_muted")
        self.be.unmute_fails = False                      # the unmute works again, with no call listed
        for _ in range(25):
            self.svc.poll_calls_once()
        self.assertNotEqual(self.svc.op_dial("owner", "c3").get("rule"), "uplink_muted")
        self.assertEqual(self.cut()["mute"], "off")


class TestMuteOnlyOnAViolation(MuteCase):
    """The approved design mutes at a confirmed routing violation, not at every
    fail-closed: a dead player or a failed attach uses (a) and (c) only."""

    def fails_by(self, setup):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        setup()
        for _ in range(8):
            self.svc.poll_calls_once()
            if self.svc.owned and self.svc.owned.get("failing"):
                break
            time.sleep(0.1)
        self.assertTrue(self.svc.owned.get("failing"), "the call must have failed closed")
        self.assertTrue(self.poll_until(lambda: ("hangup", path) in self.be.log))
        return path

    def assert_not_muted(self):
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.cut()["mute"], "off")
        self.assertIsNone(self.cut()["mute_decision"])
        self.assertFalse(self.record_file().exists())

    def test_a_dead_player_does_not_mute(self):
        path = self.fails_by(lambda: setattr(self.be, "edge_died", True))
        self.assert_not_muted()
        self.be.edge_died = False
        self.land_hangups(path)

    def test_an_uplink_that_never_attaches_does_not_mute(self):
        self.svc.attach_grace = 0.2
        self.be.attach_ready = False
        since = self.svc.events.latest_seq()
        self.assertEqual(self.svc.op_dial("owner", "c1")["status"], S.OK)
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.by_hand()
        self.be.hangup_noop = True
        self.assertTrue(self.poll_until(lambda: self.svc.owned and self.svc.owned.get("failing"), timeout=6))
        self.assert_not_muted()
        self.be.attach_ready = True
        self.land_hangups(path)

    def test_a_read_that_is_unsafe_but_names_no_violation_does_not_mute(self):
        path = self.fails_by(lambda: setattr(self.be, "routing_unsafe", True))     # unpinned: not a violation
        self.assert_not_muted()
        self.be.routing_unsafe = False
        self.land_hangups(path)

    def test_a_violation_that_arrives_while_another_cause_is_failing_the_call_does_mute(self):
        path = self.fails_by(lambda: setattr(self.be, "edge_died", True))
        self.assert_not_muted()
        self.be.remove_fails = True
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "on")
        self.be.edge_died = False
        self.finish(path)

    def test_a_violation_mutes(self):
        path = self.violate()
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "on")
        self.finish(path)


class TestHardening(MuteCase):
    """Found by the review of this redo before the mutation run."""

    def test_a_poll_that_aborts_still_re_justifies_a_held_mute(self):
        path = self.violate(pin=True)
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["mute"], "on")
        real = self.be.get_calls
        self.be.get_calls = lambda: (_ for _ in ()).throw(RuntimeError("bus error"))
        with self.assertRaises(RuntimeError):
            self.svc.poll_calls_once()
        self.be.get_calls = real
        self.assertEqual(len(self.sent(False)), 1)
        self.assertEqual(self.cut()["mute"], "off")
        self.finish(path)

    def test_the_justification_check_runs_before_anything_that_can_block(self):
        path = self.violate(pin=True)
        self.svc.poll_calls_once()
        self.be.ring(STRANGER)                       # a second call: the mute is no longer justified
        order = []
        real_check, real_set = self.be.routing_check, self.be.uplink_set_mute
        self.be.routing_check = lambda **k: (order.append("routing"), real_check(**k))[1]
        self.be.uplink_set_mute = lambda s, on: (order.append("unmute" if not on else "mute"), real_set(s, on))[1]
        self.svc.poll_calls_once()
        self.assertEqual(order[0], "unmute")

    def test_no_mute_after_the_service_stopped(self):
        path = self.violate()
        self.svc.uplink.release()
        self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.cut()["mute_reason"], "the service is stopping")
        self.finish(path)

    def test_ownership_is_read_again_after_the_second_list_read(self):
        path = self.violate()
        self.be.on_graph_read = lambda: None

        def second_read_then_disown():
            self.be.on_graph_read = None
            real = self.be.get_calls

            def once():
                self.be.get_calls = real
                with self.svc.lock:
                    self.svc._disown()               # ownership moves on right after read B
                return real()
            self.be.get_calls = once
        self.be.on_graph_read = second_read_then_disown
        self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.cut()["mute_reason"], "ownership not held")

    def test_problem_1_with_a_working_unmute_the_mute_is_off_after_that_one_poll(self):
        """The routing report naming no uplink node (two sinks for a moment) changes nothing:
        the unmute is decided from the raw node, by serial."""
        path = self.violate(pin=True)
        self.svc.poll_calls_once()
        self.be.uplink_unidentified = True
        self.be.drop(path)
        self.svc.poll_calls_once()
        self.assertNotIn(self.serial(), self.be.muted_serials)
        self.assertFalse(self.record_file().exists())
        self.assertEqual(self.cut()["mute"], "off")

    def test_problem_1_an_unreadable_mute_value_waits_and_keeps_the_record(self):
        path = self.violate(pin=True)
        self.svc.poll_calls_once()
        self.be.mute_unreadable = True
        self.be.drop(path)
        for _ in range(3):
            self.svc.poll_calls_once()
        self.assertIn(self.serial(), self.be.muted_serials)       # it cannot be proven off: still owed
        self.assertTrue(self.record_file().exists())
        self.assertEqual(self.cut()["mute"], "clearing")
        self.be.mute_unreadable = False
        self.svc.poll_calls_once()
        self.assertNotIn(self.serial(), self.be.muted_serials)
        self.assertFalse(self.record_file().exists())

    def test_reads_that_took_too_long_do_not_count_as_fresh(self):
        path = self.violate()
        self.be.on_graph_read = lambda: time.sleep(0.25)
        with mock.patch("sparephone.uplink.DECISION_BUDGET", 0.05):
            self.svc.poll_calls_once()
        self.assertEqual(self.sent(), [])
        self.assertIn("too long", self.cut()["mute_reason"])
        self.be.on_graph_read = None
        self.finish(path)

    def test_a_slow_proof_never_delays_the_hangup(self):
        path = self.violate()
        reads = []
        self.be.on_graph_read = lambda: (reads.append(1), time.sleep(0.8) if len(reads) == 2 else None)
        t = __import__("threading").Thread(target=self.svc.poll_calls_once, daemon=True)
        t.start()
        deadline = time.monotonic() + 0.6
        while ("hangup", path) not in self.be.log and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn(("hangup", path), self.be.log, "the hang-up must start before the proof finishes")
        t.join(5)
        self.be.on_graph_read = None
        self.finish(path)

    def test_a_violation_the_report_cannot_name_ids_for_is_not_reported_clean(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.uplink_drifted = True            # the report says "uplink fed by ..." with no link ids
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["links"], "unidentified")
        self.be.uplink_drifted = False
        self.land_hangups(path)

    def test_no_link_is_removed_while_our_call_is_held_beside_a_persons_active_call(self):
        """A link into the uplink may be the person's own microphone on the call they are on."""
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        other = self.be.ring(STRANGER)
        self.be.set_state(other, "active")
        self.be.set_state(path, "held")
        self.svc.poll_calls_once()
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertEqual(self.be.removed_links, [])
        self.assertEqual(self.names("uplink_remove_foreign"), [])
        self.assertEqual(self.cut()["links"], "other_call")
        self.assertEqual(self.sent(), [])                      # and nothing is muted: another call is listed
        self.be.drop(other)
        self.be.graph_state = "pinned"
        self.be.hangup_noop = False
        self.svc.op_hangup()

    def test_links_are_removed_when_the_other_call_is_held(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        other = self.be.ring(STRANGER)
        self.be.set_state(other, "held")
        self.svc.poll_calls_once()
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertEqual(len(self.be.removed_links), 1)
        self.be.drop(other)
        self.be.graph_state = "pinned"
        self.be.hangup_noop = False
        self.svc.op_hangup()

    def test_stopping_with_no_call_of_ours_deletes_no_link(self):
        """A person on the handset through this computer: their microphone link is not ours."""
        write_cfg(self.cfg, inbound_answer='"any"')
        self.by_hand()
        path = self.be.ring(STRANGER)
        self.be.set_state(path, "active")
        self.svc.poll_calls_once()
        self.be.graph_state = "mic"
        self.assertIsNone(self.svc.owned)
        self.svc.shutdown()
        self.assertEqual(self.names("uplink_remove_foreign"), [])
        self.assertEqual(self.be.removed_links, [])

    def test_with_the_list_unreadable_the_mute_check_runs_before_the_routing_check(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        order = []
        real_on_poll, real_check = self.svc.uplink.on_poll, self.svc._check_routing
        self.svc.uplink.on_poll = lambda c, o: (order.append("uplink"), real_on_poll(c, o))[1]
        self.svc._check_routing = lambda: (order.append("routing"), real_check())[1]
        self.be.calls_fail = True
        self.svc.poll_calls_once()
        self.be.calls_fail = False
        self.assertEqual(order[:2], ["uplink", "routing"])
        del self.svc.uplink.on_poll, self.svc._check_routing
        self.be.hangup_noop = False
        self.svc.op_hangup()

    def test_a_poll_step_that_raises_does_not_stop_the_routing_check_or_part_a(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        with mock.patch.object(self.svc.uplink, "on_poll", side_effect=PermissionError("unlink")):
            self.svc.poll_calls_once()
        self.assertEqual(len(self.be.removed_links), 1)
        self.land_hangups(path)

    def test_our_own_audio_stops_before_the_mute_proof_reads_anything(self):
        path = self.violate(pin=True)
        order = []
        real = self.be.audio_stop
        self.be.audio_stop = lambda h: (order.append("audio_stop"), real(h))[1]
        self.be.on_graph_read = lambda: order.append("graph")
        self.svc.poll_calls_once()
        self.be.on_graph_read = None
        self.assertIn("audio_stop", order)
        self.assertEqual(order[-1], "graph", order)            # the proof's own graph read came after the stop
        self.finish(path)

    def test_a_record_that_cannot_be_read_blocks_calls_and_unmutes_every_uplink_of_the_phone(self):
        from sparephone.service import PhoneService
        self.be.muted_serials.add(7000)
        self.record_file().write_text("garbage")
        svc2 = PhoneService(self.be, config_path=self.cfg, state_dir=Path(self.tmp.name) / "state",
                            state_file=self.svc.state_file, dtmf_delay=0.05, dtmf_gap=0.01)
        st = svc2.uplink.status()
        self.assertEqual(st["mute"], "clearing")
        self.assertIn("record", st["problem"])
        self.assertTrue(svc2.uplink.blocks_new_call())
        self.assertEqual(self.sent(True), [])                  # never a mute from here
        svc2.poll_calls_once()
        self.assertEqual(self.be.muted_serials, set())
        self.assertFalse(svc2.uplink.blocks_new_call())
        self.assertFalse(self.record_file().exists())


if __name__ == "__main__":
    unittest.main()
