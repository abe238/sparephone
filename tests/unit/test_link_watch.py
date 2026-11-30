"""link_watch: judging (canned graphs and the real call capture), and main()
verdicts with a FAKE CLOCK (no wall-clock dependence) and the graph and call
list mocked. It must never PASS having verified nothing."""
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import link_watch  # noqa: E402
from test_links import HEADSET, PHONE, Graph, pinned_call  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "live-call-e9fd96e.json"


def idx(g):
    nodes, ports, links = {}, {}, []
    for o in (g.objs if isinstance(g, Graph) else g):
        t, info = o["type"], o.get("info") or {}
        if t.endswith(":Node"):
            nodes[o["id"]] = info.get("props") or {}
        elif t.endswith(":Port"):
            ports[o["id"]] = info.get("props") or {}
        elif t.endswith(":Link"):
            links.append(info)
    return nodes, ports, links


def good_graph():
    g = Graph()
    rx, tx, up, far = pinned_call(g)
    g.link(tx, "monitor_MONO", up, "input_MONO")
    g.link(far, "output_MONO", rx, "playback_MONO")
    return g, rx, tx, up, far


class TestJudge(unittest.TestCase):
    def test_good(self):
        g, *_ = good_graph()
        n, seen, bad, up_ok, far_ok = link_watch.judge(*idx(g))
        self.assertEqual((n, bad, up_ok, far_ok), (2, set(), True, True))

    def test_inactive_links_are_not_linked(self):
        g, *_ = good_graph()
        for o in g.objs:
            if o["type"].endswith(":Link"):
                o["info"]["state"] = "error"
        _, _, bad, up_ok, far_ok = link_watch.judge(*idx(g))
        self.assertEqual((bad, up_ok, far_ok), (set(), False, False))

    def test_headset_mic_on_uplink_and_speaker(self):
        g, rx, tx, up, far = good_graph()
        hs = g.node(f"bluez_input.{HEADSET}.0", "Audio/Source", **{"api.bluez5.profile": "headset-head-unit"})
        g.link(hs, "capture_MONO", up, "input_MONO")
        spk = g.node("alsa_output.pci", "Audio/Sink")
        g.link(far, "output_MONO", spk, "playback_FL")
        _, _, bad, _, _ = link_watch.judge(*idx(g))
        self.assertEqual(len(bad), 2)
        self.assertFalse(any(PHONE in b or HEADSET in b for b in bad))

    def test_unrecognized_bluetooth_stream_is_a_violation(self):
        g = Graph()
        n = g.node(f"bluez_output.{PHONE}.1", "Stream/Input/Audio")      # neither key
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_FL", n, "input_MONO")
        _, _, bad, _, _ = link_watch.judge(*idx(g))
        self.assertTrue(any("unrecognized" in b for b in bad))

    def test_call_tx_feeders_and_the_test_player_flag(self):
        g, rx, tx, up, far = good_graph()
        t = g.node("sparephone-test-tx", "Stream/Output/Audio")
        g.link(t, "output_MONO", tx, "input_MONO")                        # any port counts
        self.assertTrue(link_watch.judge(*idx(g))[2])
        self.assertEqual(link_watch.judge(*idx(g), allowed=("sparephone-tx", "sparephone-test-tx"))[2], set())

    def test_real_capture_identified_by_factory_key_alone(self):
        objs = json.loads(FIXTURE.read_text())
        for o in objs:
            p = (o.get("info") or {}).get("props") or {}
            p.pop("api.bluez5.profile", None)                             # only factory.name remains
        n, seen, bad, up_ok, far_ok = link_watch.judge(*idx(objs))
        self.assertEqual(n, 2)
        self.assertTrue(up_ok and far_ok)


class FakeTime:
    def __init__(self):
        self.t = 0.0

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.001)


class ReadyEvents:
    """A stand-in event watcher: ready, nothing seen (the poller decides)."""
    def __init__(self, allowed=(), ready=True, violations=None, unready_ticks=0):
        import threading
        self.ready, self.gaps, self.events = ready, 0, 0
        self.ever_ready = ready
        self.violations, self.lock = dict(violations or {}), threading.Lock()
        self.links, self.desyncs = None, 0

    def link_set(self):
        return self.links if self.ready else None

    def desync(self):
        self.desyncs += 1

    def close(self):
        pass


def run_main(argv, graph_fn, calls_seq, slow_at=None, events=None):
    ft = FakeTime()
    calls = iter(calls_seq)
    reads = [0]

    def graph():
        reads[0] += 1
        if slow_at is not None and reads[0] == slow_at:
            ft.t += 0.5                                    # one 500 ms read
        return graph_fn()
    with mock.patch.object(link_watch, "read_graph", side_effect=graph), \
            mock.patch.object(link_watch, "call_count", side_effect=lambda: next(calls, 0)):
        return link_watch.main(argv, clock=ft.clock, sleep=ft.sleep, poll_calls_in_thread=False,
                               events=events or (lambda allowed: ReadyEvents(allowed)))


def boom():
    raise subprocess.CalledProcessError(1, ["pw-dump"])


class TestVerdicts(unittest.TestCase):
    def test_failed_reads_are_not_clean(self):
        self.assertEqual(run_main(["--seconds", "1"], boom, []), 2)

    def test_seconds_without_evidence_is_unverified(self):
        g = Graph()
        pinned_call(g)
        self.assertEqual(run_main(["--seconds", "1"], lambda: idx(g), []), 2)
        self.assertEqual(run_main(["--seconds", "1", "--idle-ok"], lambda: idx(g), []), 0)

    def test_no_call_seen_fails(self):
        g, *_ = good_graph()
        self.assertEqual(run_main(["--call", "--max", "2"], lambda: idx(g), [0] * 1000), 2)

    def test_call_never_linked_fails(self):
        g = Graph()
        pinned_call(g)
        self.assertEqual(run_main(["--call", "--max", "20"], lambda: idx(g), [1] * 50 + [0] * 1000), 2)

    def test_violation_fails(self):
        g, rx, tx, up, far = good_graph()
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_FL", up, "input_MONO")
        self.assertEqual(run_main(["--seconds", "1"], lambda: idx(g), []), 1)

    def test_clean_linked_call_passes(self):
        g, *_ = good_graph()
        self.assertEqual(run_main(["--call", "--max", "60"], lambda: idx(g), [1] * 100 + [0] * 1000), 0)

    def test_a_slow_read_during_the_call_is_exit_3(self):
        g, *_ = good_graph()
        self.assertEqual(run_main(["--call", "--max", "60"], lambda: idx(g), [1] * 100 + [0] * 1000,
                                  slow_at=40), 3)

    def test_many_failed_reads_among_good_ones_is_exit_3(self):
        g, *_ = good_graph()
        n = [0]

        def flaky():
            n[0] += 1
            if n[0] % 5 == 0:
                boom()
            return idx(g)
        self.assertEqual(run_main(["--call", "--max", "60"], flaky, [1] * 100 + [0] * 1000), 3)

    def test_unknown_call_state_does_not_end_the_watch(self):
        g, *_ = good_graph()
        seq = [1] * 20 + [None] * 60 + [1] * 20 + [0] * 1000      # 60 unknown polls mid-call
        self.assertEqual(run_main(["--call", "--max", "60"], lambda: idx(g), seq), 3)


def pwmon_blocks(g, kind="added:"):
    """Render Graph objects the way `pw-mon -N -a -p` prints them."""
    out = []
    for o in (g.objs if isinstance(g, Graph) else g):
        t, info = o["type"], o.get("info") or {}
        lines = [kind, f"\tid: {o['id']}", "\tpermissions: r-x--", f"\ttype: {t} (version 3)"]
        if t.endswith(":Link"):
            for k in ("output-node-id", "output-port-id", "input-node-id", "input-port-id"):
                lines.append(f"\t{k}: {info.get(k)}")
            lines.append(f' \tstate: "{info.get("state", "active")}"')
            lines += [" \tformat:", "   audio/dsp"]
        if t.endswith(":Port"):
            lines.append(f'\tdirection: "{(info.get("direction") or "input")}"')
        lines.append(" \tproperties:")
        for k, v in (info.get("props") or {}).items():
            lines.append(f' \t\t{k} = "{v}"')
        out += lines + [""]
    return out


def removed(oid):
    return ["removed:", f"\tid: {oid}", ""]


class TestEventGraph(unittest.TestCase):
    def feed(self, lines, allowed=(link_watch.PLAYER,)):
        bad = set()
        eg = link_watch.EventGraph(allowed, on_event=lambda g: bad.update(g.judge()[2]))
        for line in lines:
            eg.feed(line + "\n")
        return eg, bad

    def test_good_call_parses_and_is_clean(self):
        g, *_ = good_graph()
        eg, bad = self.feed(pwmon_blocks(g))
        n_call, seen, b, up_ok, far_ok = eg.judge()
        self.assertEqual((n_call, b, up_ok, far_ok), (2, set(), True, True))
        self.assertEqual(bad, set())

    def test_a_transient_mic_link_between_polls_is_caught(self):
        g, rx, tx, up, far = good_graph()
        lines = pwmon_blocks(g)
        before = {o["id"] for o in g.objs}
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_FL", up, "input_MONO")
        new = [o for o in g.objs if o["id"] not in before]
        link_id = next(o["id"] for o in new if o["type"].endswith(":Link"))
        lines += pwmon_blocks(new) + removed(link_id)        # gone again before any poll
        eg, bad = self.feed(lines)
        self.assertTrue(any("alsa_input" in v for v in bad), bad)
        self.assertEqual(eg.judge()[2], set())               # and the final graph looks clean

    def test_changed_and_removed_are_applied(self):
        g, rx, tx, up, far = good_graph()
        eg, _ = self.feed(pwmon_blocks(g) + removed(rx))
        self.assertNotIn(rx, eg.nodes)
        self.assertIn(rx, eg.seen)

    def test_the_unheaded_core_block_is_skipped(self):
        core = ["\ttype: PipeWire:Interface:Core", "\tcookie: 1", '\tname: "pipewire-0"',
                "*\tproperties:", '*\t\tcore.daemon = "true"', ""]
        g, *_ = good_graph()
        eg, bad = self.feed(core + pwmon_blocks(g))
        self.assertEqual(eg.judge()[0], 2)

    def test_multiline_values_with_blank_lines(self):
        """Module args in real pw-mon output span lines and contain blank lines."""
        mod = ["added:", "\tid: 17", "\ttype: PipeWire:Interface:Module (version 3)", '\targs: "{',
               "            # comment: x = y", "", "            #access.legacy = true", '        }"',
               " \tproperties:", ' \t\tmodule.name = "m"', ""]
        g, *_ = good_graph()
        eg, bad = self.feed(mod + pwmon_blocks(g))
        self.assertEqual(eg.judge()[0], 2)
        self.assertIn(17, eg.seen)

    def test_a_stray_quote_is_a_gap_not_a_silent_skip(self):
        g, *_ = good_graph()
        bad_node = ["added:", "\tid: 5", "\ttype: PipeWire:Interface:Node (version 3)", " \tproperties:",
                    ' \t\tmedia.name = "Bob\'s "best mix"', ""]       # 3 quotes: odd
        eg = link_watch.EventGraph()
        with self.assertRaises(ValueError):
            for line in bad_node + pwmon_blocks(g):
                eg.feed(line + "\n")

    def test_real_capture_sees_the_probe_link_come_and_go(self):
        """A redacted live `pw-mon -N -a -p` capture: two throwaway Internal sinks
        and a 0.8 s pw-link -m between them (core block, module args with blank
        lines, Link block, removals)."""
        names = {}
        appeared = []

        def on(g):
            for l in g.links.values():
                key = (g.nodes.get(l.get("output-node-id"), {}).get("node.name"),
                       g.ports.get(l.get("output-port-id"), {}).get("port.name"),
                       g.nodes.get(l.get("input-node-id"), {}).get("node.name"),
                       g.ports.get(l.get("input-port-id"), {}).get("port.name"), l.get("state"))
                if key not in appeared:
                    appeared.append(key)
        eg = link_watch.EventGraph(on_event=on)
        for line in (Path(__file__).resolve().parent / "fixtures" / "pwmon-probe-link.txt").open():
            eg.feed(line)
        eg.feed("\n")
        self.assertIn(("lwprobe_a", "monitor_MONO", "lwprobe_b", "playback_MONO", "active"), appeared)
        self.assertEqual(eg.links, {})                   # removed again at the end
        self.assertFalse(any("lwprobe" in str(p.get("node.name")) for p in eg.nodes.values()))

    def test_garbage_raises(self):
        eg = link_watch.EventGraph()
        with self.assertRaises(ValueError):
            for line in ("Hello there", ""):
                eg.feed(line)


class FakeMon:
    def __init__(self, lines):
        self.stdout = iter([l + "\n" for l in lines])

    def terminate(self):
        pass


class TestEventWatcher(unittest.TestCase):
    def test_ready_only_after_every_dumped_id_is_seen(self):
        g, *_ = good_graph()
        ids = {o["id"] for o in g.objs}
        w = link_watch.EventWatcher(popen=lambda *a, **k: FakeMon(pwmon_blocks(g)[: 6]),
                                    ids=lambda: ids, ready_timeout=0.3)
        w.run_once()                                         # truncated stream: never complete
        self.assertFalse(w.ready)
        self.assertEqual(w.gaps, 1)                          # pw-mon ended: a gap

    def test_a_complete_view_is_ready_and_judged(self):
        g, rx, tx, up, far = good_graph()
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.port(mic, "capture_FL", "out")
        g.link(mic, "capture_FL", up, "input_MONO")
        ids = {o["id"] for o in g.objs}
        import threading
        gate = threading.Event()

        class Slow(FakeMon):
            def __init__(self, lines):
                def gen():
                    for l in lines:
                        yield l + "\n"
                    gate.wait(2)                             # stay "running" until judged
                self.stdout = gen()
        w = link_watch.EventWatcher(popen=lambda *a, **k: Slow(pwmon_blocks(g)), ids=lambda: ids)
        t = threading.Thread(target=w.run_once)
        t.start()
        for _ in range(100):
            if w.violations:
                break
            __import__("time").sleep(0.02)
        gate.set()
        t.join()
        self.assertTrue(any("alsa_input" in v for v in w.violations))


class TestEventVerdicts(unittest.TestCase):
    def test_event_violation_fails_even_if_polls_look_clean(self):
        g, *_ = good_graph()
        ev = lambda allowed: ReadyEvents(allowed, violations={"uplink fed by alsa_input": "00:00:00"})
        self.assertEqual(run_main(["--call", "--max", "60"], lambda: idx(g), [1] * 100 + [0] * 1000,
                                  events=ev), 1)

    def test_event_watcher_not_ready_during_the_call_is_exit_3(self):
        g, *_ = good_graph()
        ev = lambda allowed: ReadyEvents(allowed, ready=False)
        self.assertEqual(run_main(["--call", "--max", "60"], lambda: idx(g), [1] * 100 + [0] * 1000,
                                  events=ev), 3)

    def test_never_ready_fails_seconds_mode_too(self):
        g, *_ = good_graph()
        ev = lambda allowed: ReadyEvents(allowed, ready=False)
        self.assertEqual(run_main(["--seconds", "1", "--idle-ok"], lambda: idx(g), [], events=ev), 3)

    def test_a_persistent_disagreement_with_pw_dump_is_a_desync(self):
        g, *_ = good_graph()
        made = []

        def ev(allowed):
            e = ReadyEvents(allowed)
            e.links = set()                              # the event view sees no links at all
            made.append(e)
            return e
        run_main(["--seconds", "1", "--idle-ok"], lambda: idx(g), [], events=ev)
        self.assertGreater(made[0].desyncs, 0)

    def test_agreement_is_not_a_desync(self):
        g, *_ = good_graph()
        made = []

        def ev(allowed):
            e = ReadyEvents(allowed)
            e.links = link_watch.link_set(idx(g)[2])
            made.append(e)
            return e
        self.assertEqual(run_main(["--seconds", "1"], lambda: idx(g), [], events=ev), 0)
        self.assertEqual(made[0].desyncs, 0)

    def test_no_events_flag_polls_only(self):
        g, *_ = good_graph()
        self.assertEqual(run_main(["--call", "--max", "60", "--no-events"], lambda: idx(g),
                                  [1] * 100 + [0] * 1000, events=lambda a: 1 / 0), 0)


class TestReadGraph(unittest.TestCase):
    def test_bad_pw_dump_raises(self):
        for out, code in (("", 0), ("[]", 0), ("not json", 0), ("[{}]", 1)):
            res = mock.Mock(stdout=out, returncode=code)
            side = subprocess.CalledProcessError(1, ["pw-dump"]) if code else None
            with mock.patch("subprocess.run", return_value=res, side_effect=side):
                with self.assertRaises(Exception, msg=repr(out)):
                    link_watch.read_graph()


if __name__ == "__main__":
    unittest.main()
