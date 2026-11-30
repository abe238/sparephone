"""keep_awake: the config choice, the power-source read, and when the lock is
held. No logind and no real power files: both are injected or temp folders."""
import ast
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import keep_awake as ka  # noqa: E402
from sparephone.policy import load_config  # noqa: E402
from sparephone.service import PhoneService  # noqa: E402
from fakes import FakeBackend  # noqa: E402

OWNER_LINE = 'owner = "+12025550100"\n'


class Lock:
    def __init__(self, log):
        self.log, self.closed = log, False
        log.append("take")

    def close(self):
        self.closed = True
        self.log.append("release")


class World:
    def __init__(self, mode="plugged_in", mains=True):
        self.mode, self.mains, self.log, self.refuse = mode, mains, [], None

    def inhibit(self):
        if self.refuse:
            raise self.refuse
        return Lock(self.log)

    def keeper(self):
        return ka.KeepAwake(lambda: self.mode, self.inhibit, lambda: self.mains)


def seen(k):
    """The view without its age."""
    v = k.view()
    v.pop("looked_s_ago")
    return v


class TestConfig(unittest.TestCase):
    def cfg(self, body):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text(body)
            os.chmod(p, 0o600)
            return load_config(p)

    def test_a_valid_config_without_the_key_is_plugged_in(self):
        c = self.cfg(OWNER_LINE)
        self.assertTrue(c.loaded)
        self.assertEqual(c.keep_awake, "plugged_in")

    def test_each_mode_is_accepted(self):
        for mode in ka.MODES:
            self.assertEqual(self.cfg(OWNER_LINE + f'keep_awake = "{mode}"\n').keep_awake, mode)

    def test_a_missing_or_invalid_config_is_off(self):
        self.assertEqual(load_config("/nonexistent").keep_awake, "off")
        self.assertEqual(self.cfg("owner = \n").keep_awake, "off")

    def test_a_bad_value_is_a_config_problem_not_a_quiet_default(self):
        for bad in ('"on"', '"Always"', "true", "1", '""'):
            c = self.cfg(OWNER_LINE + f"keep_awake = {bad}\n")
            self.assertFalse(c.loaded, bad)
            self.assertEqual(c.problem, "invalid config (keep_awake)", bad)
            self.assertEqual(c.keep_awake, "off", bad)

    def test_the_module_and_the_config_agree_on_the_modes(self):
        from sparephone import policy
        self.assertEqual(ka.MODES, policy.KEEP_AWAKE_MODES)


class TestOnMains(unittest.TestCase):
    def supplies(self, **entries):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for name, files in entries.items():
            (Path(d.name) / name).mkdir()
            for f, text in files.items():
                (Path(d.name) / name / f).write_text(text + "\n")
        return d.name

    def test_a_mains_supply_decides(self):
        bat = {"type": "Battery", "status": "Full"}
        self.assertIs(ka.read_on_mains(self.supplies(ADP1={"type": "Mains", "online": "1"}, BAT0=bat)), True)
        self.assertIs(ka.read_on_mains(self.supplies(ADP1={"type": "Mains", "online": "0"}, BAT0=bat)), False)

    def test_one_of_two_chargers_online_is_mains(self):
        self.assertIs(ka.read_on_mains(self.supplies(A={"type": "Mains", "online": "0"},
                                                     B={"type": "Mains", "online": "1"})), True)

    def test_a_listed_charger_that_cannot_be_read_is_unknown(self):
        self.assertIsNone(ka.read_on_mains(self.supplies(ADP1={"type": "Mains"},
                                                         BAT0={"type": "Battery", "status": "Charging"})))

    def test_a_usb_charger_counts_when_there_is_no_mains_supply(self):
        self.assertIs(ka.read_on_mains(self.supplies(ucsi={"type": "USB_PD", "online": "1"})), True)
        self.assertIs(ka.read_on_mains(self.supplies(ucsi={"type": "USB", "online": "0"},
                                                     BAT0={"type": "Battery", "status": "Charging"})), False)

    def test_only_a_battery_goes_by_its_status(self):
        for status, want in (("Discharging", False), ("Charging", True), ("Full", True), ("Not charging", True),
                             ("Unknown", None)):
            self.assertIs(ka.read_on_mains(self.supplies(BAT0={"type": "Battery", "status": status})), want, status)
        self.assertIsNone(ka.read_on_mains(self.supplies(BAT0={"type": "Battery"})))     # no status file

    def test_a_draining_battery_beats_any_charger(self):
        """Review of the first version: these answered "mains" while the battery drained."""
        drain = {"type": "Battery", "status": "Discharging"}
        self.assertIs(ka.read_on_mains(self.supplies(ADP1={"type": "Mains", "online": "1"}, BAT0=drain)), False)
        self.assertIs(ka.read_on_mains(self.supplies(ucsi={"type": "USB", "online": "1"}, BAT0=drain)), False)
        self.assertIs(ka.read_on_mains(self.supplies(ups={"type": "UPS", "status": "Discharging"})), False)
        self.assertIs(ka.read_on_mains(self.supplies(ups={"type": "UPS", "status": "Charging"})), True)
        two = self.supplies(BAT0={"type": "Battery", "status": "Full"}, BAT1=drain,
                            ADP1={"type": "Mains", "online": "1"})
        self.assertIs(ka.read_on_mains(two), False)

    def test_a_peripherals_battery_or_charger_is_never_counted(self):
        phone = {"type": "Battery", "status": "Discharging", "scope": "Device"}
        cable = {"type": "USB", "online": "1", "scope": "Device"}
        self.assertIs(ka.read_on_mains(self.supplies(mouse=phone)), True)               # a desktop with a mouse
        self.assertIs(ka.read_on_mains(self.supplies(cable=cable, BAT0={"type": "Battery", "status": "Discharging"})),
                      False)
        # this laptop's own shape: a mains adapter, its battery, and a phone's battery with no status
        self.assertIs(ka.read_on_mains(self.supplies(ADP1={"type": "Mains", "online": "0"},
                                                     BAT0={"type": "Battery", "status": "Discharging"},
                                                     apple={"type": "Battery"})), False)

    def test_no_supply_at_all_is_mains_and_no_folder_is_unknown(self):
        self.assertIs(ka.read_on_mains(self.supplies()), True)
        self.assertIsNone(ka.read_on_mains("/nonexistent/power"))


class TestWhenItHolds(unittest.TestCase):
    def test_off_never_takes_the_lock(self):
        w = World(mode="off")
        k = w.keeper()
        k.step()
        self.assertEqual(w.log, [])
        self.assertEqual(seen(k), {"mode": "off", "held": False, "on_mains": None, "problem": None})

    def test_plugged_in_holds_on_mains_and_takes_it_once(self):
        w = World()
        k = w.keeper()
        for _ in range(3):
            k.step()
        self.assertEqual(w.log, ["take"])
        self.assertEqual(seen(k), {"mode": "plugged_in", "held": True, "on_mains": True, "problem": None})

    def test_unplugging_releases_and_plugging_in_takes_it_again(self):
        w = World()
        k = w.keeper()
        k.step()
        w.mains = False
        k.step()
        k.step()
        self.assertEqual(w.log, ["take", "release"])
        self.assertEqual(seen(k), {"mode": "plugged_in", "held": False, "on_mains": False, "problem": None})
        w.mains = True
        k.step()
        self.assertEqual(w.log, ["take", "release", "take"])

    def test_an_unknown_power_source_does_not_hold_and_says_why(self):
        w = World(mains=None)
        k = w.keeper()
        k.step()
        self.assertEqual(w.log, [])
        self.assertIn("could not be read", k.view()["problem"])
        w.mains = True
        k.step()
        w.mains = None                                   # it becomes unknown while held: released
        k.step()
        self.assertEqual(w.log, ["take", "release"])

    def test_a_power_read_that_raises_is_unknown(self):
        k = ka.KeepAwake(lambda: "plugged_in", lambda: self.fail("must not take"), lambda: 1 / 0)
        k.step()
        self.assertFalse(k.view()["held"])
        self.assertIsNotNone(k.view()["problem"])

    def test_always_holds_on_battery_and_never_reads_the_power_source(self):
        k = ka.KeepAwake(lambda: "always", lambda: Lock([]), lambda: self.fail("not read in this mode"))
        k.step()
        self.assertEqual(seen(k), {"mode": "always", "held": True, "on_mains": None, "problem": None})

    def test_a_config_change_is_followed_at_the_next_look(self):
        w = World(mode="always", mains=False)
        k = w.keeper()
        k.step()
        w.mode = "plugged_in"                            # on battery: released
        k.step()
        w.mode = "always"
        k.step()
        w.mode = "off"
        k.step()
        self.assertEqual(w.log, ["take", "release", "take", "release"])

    def test_a_config_that_cannot_be_read_or_an_unknown_mode_is_off(self):
        w = World()
        k = w.keeper()
        k.step()
        w.mode = "forever"
        k.step()
        self.assertEqual((w.log, k.view()["mode"]), (["take", "release"], "off"))
        k2 = ka.KeepAwake(lambda: 1 / 0, lambda: self.fail("must not take"), lambda: True)
        k2.step()
        self.assertEqual(k2.view()["mode"], "off")

    def test_a_refusal_is_a_problem_logged_once_and_tried_again(self):
        w = World()
        w.refuse = PermissionError("no")
        k = w.keeper()
        with self.assertLogs("sparephone.keep_awake", level="WARNING") as got:
            k.step()
            k.step()
            k.step()
        self.assertEqual(len(got.records), 1)            # not one line every look
        v = k.view()
        self.assertFalse(v["held"])
        self.assertIn("refused", v["problem"])
        self.assertIn("PermissionError", v["problem"])
        w.refuse = None
        k.step()
        self.assertEqual(seen(k), {"mode": "plugged_in", "held": True, "on_mains": True, "problem": None})

    def test_close_releases_and_nothing_is_taken_afterwards(self):
        w = World()
        k = w.keeper()
        k.step()
        k.close()
        k.close()
        k.step()
        self.assertEqual(w.log, ["take", "release"])
        self.assertFalse(k.view()["held"])

    def test_the_thread_looks_at_once_and_close_stops_it(self):
        w = World()
        k = ka.KeepAwake(lambda: w.mode, w.inhibit, lambda: w.mains, poll_s=30)
        k.start()
        for _ in range(100):
            if w.log:
                break
            k._stop.wait(0.01)
        k.close()
        k._thread.join(2)
        self.assertFalse(k._thread.is_alive())
        self.assertEqual(w.log, ["take", "release"])


class TestStatusNeverWaits(unittest.TestCase):
    """Review of the first version: one lock was held across the request to
    logind, status waited on it, and a voice agent reads two slow status
    replies as the call being gone."""

    def slow(self):
        import threading
        self.entered, self.go, self.log = threading.Event(), threading.Event(), []

        def inhibit():
            self.entered.set()
            self.go.wait(5)
            return Lock(self.log)
        k = ka.KeepAwake(lambda: "always", inhibit, lambda: True)
        t = threading.Thread(target=k.step, daemon=True)
        t.start()
        self.assertTrue(self.entered.wait(2))
        return k, t

    def test_view_answers_at_once_while_logind_is_slow(self):
        import time
        k, t = self.slow()
        t0 = time.monotonic()
        v = k.view()
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual((v["held"], v["looked_s_ago"]), (False, None))      # nothing finished yet, and it says so
        self.go.set()
        t.join(2)
        self.assertTrue(k.view()["held"])

    def test_a_second_look_does_not_queue_behind_a_slow_one(self):
        import time
        k, t = self.slow()
        t0 = time.monotonic()
        k.step()
        self.assertLess(time.monotonic() - t0, 0.2)
        self.go.set()
        t.join(2)
        self.assertEqual(self.log, ["take"])

    def test_close_does_not_wait_for_a_stuck_look_and_the_late_lock_is_released(self):
        import time
        k, t = self.slow()
        t0 = time.monotonic()
        k.close(wait_s=0.1)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.go.set()                                    # logind answers after the stop
        t.join(2)
        self.assertEqual(self.log, ["take", "release"])
        self.assertFalse(k.view()["held"])

    def test_the_age_of_the_last_look_is_shown(self):
        now = [100.0]
        k = ka.KeepAwake(lambda: "off", lambda: None, lambda: True, clock=lambda: now[0])
        self.assertIsNone(k.view()["looked_s_ago"])
        k.step()
        now[0] += 42
        self.assertEqual(k.view()["looked_s_ago"], 42.0)


class TestWhatItSaysAtStart(unittest.TestCase):
    """The feature switches on at an upgrade: one line at start either way,
    then only when something changes."""

    def lines(self, w, steps=3):
        k = w.keeper()
        with self.assertLogs("sparephone.keep_awake", level="INFO") as got:
            for _ in range(steps):
                k.step()
        return k, [(r.levelname, r.getMessage()) for r in got.records]

    def test_held_and_not_held_each_say_so_once(self):
        _, held = self.lines(World())
        self.assertEqual(len(held), 1)
        self.assertIn("a closed lid will not suspend", held[0][1])
        for w, word in ((World(mode="off"), "keep_awake = off: nothing is held"),
                        (World(mains=False), "on battery")):
            _, got = self.lines(w)
            self.assertEqual(len(got), 1, got)
            self.assertEqual(got[0][0], "INFO")
            self.assertIn(word, got[0][1])

    def test_a_change_is_said_once(self):
        w = World()
        k = w.keeper()
        k.step()
        w.mains = False
        with self.assertLogs("sparephone.keep_awake", level="INFO") as got:
            k.step()
            k.step()
        self.assertEqual(len(got.records), 1)
        self.assertIn("on battery", got.records[0].getMessage())


class TestWhatIsHeldAndWhere(unittest.TestCase):
    def test_the_request_is_the_lid_switch_only(self):
        """Not sleep (the owner's own suspend and the low-battery action must
        still work) and not idle (the screen must still lock)."""
        self.assertEqual(ka.WHAT, "handle-lid-switch")
        src = (ROOT / "sparephone" / "keep_awake.py").read_text()
        self.assertIn('manager.Inhibit(WHAT, WHO, WHY, "block", timeout=INHIBIT_TIMEOUT_S)', src)
        self.assertLessEqual(ka.INHIBIT_TIMEOUT_S, 5.0)

    def test_the_bus_connection_has_no_main_loop_attached(self):
        """The daemon's default GLib loop runs on another thread; a private
        connection attached to it and closed from this thread is the libdbus
        race daemon.py already warns about."""
        src = (ROOT / "sparephone" / "keep_awake.py").read_text()
        self.assertIn("dbus.SystemBus(private=True, mainloop=dbus.mainloop.NULL_MAIN_LOOP)", src)
        self.assertEqual(src.count("dbus.SystemBus("), 1)

    def test_the_lock_object_closes_its_descriptor_once(self):
        r, w = os.pipe()
        self.addCleanup(os.close, w)
        lock = ka._LogindLock(r)
        lock.close()
        lock.close()                                     # a second close must not close a reused number
        with self.assertRaises(OSError):
            os.fstat(r)

    def test_a_service_has_none_unless_the_daemon_sets_one(self):
        with tempfile.TemporaryDirectory() as d:
            svc = PhoneService(FakeBackend(), config_path=Path(d) / "c.toml", state_dir=Path(d) / "s",
                               state_file=Path(d) / "call-state.json")
            self.assertIsNone(svc.keep_awake)
            self.assertIsNone(svc.op_status()["keep_awake"])
            w = World()
            svc.keep_awake = w.keeper()
            svc.keep_awake.step()
            got = svc.op_status()["keep_awake"]
            self.assertEqual({k: got[k] for k in ("mode", "held", "on_mains", "problem")},
                             {"mode": "plugged_in", "held": True, "on_mains": True, "problem": None})
            self.assertIsNotNone(got["looked_s_ago"])

    def test_only_the_daemon_wires_logind_and_only_for_the_linux_backend(self):
        users = [p.name for p in (ROOT / "sparephone").rglob("*.py")
                 if "logind_inhibit" in p.read_text() and p.name != "keep_awake.py"]
        self.assertEqual(users, ["daemon.py"])
        tree = ast.parse((ROOT / "sparephone" / "daemon.py").read_text())
        guarded = [n for n in ast.walk(tree) if isinstance(n, ast.If)
                   and ast.unparse(n.test) == "backend_name == 'dbus'"
                   and "logind_inhibit" in ast.unparse(n)]
        self.assertEqual(len(guarded), 1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main()
