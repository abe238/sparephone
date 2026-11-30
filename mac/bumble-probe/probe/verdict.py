"""PASS/FAIL logic for the call stage. Pure functions, no I/O, no Bumble import.

The numeric thresholds below are first guesses, not measured values. They have never been
checked against a real adapter and phone; expect to tune them after the first supervised run.
"""
import dataclasses
import json

MIN_AUDIO_SECONDS = 3.0  # shorter than this and nothing can be concluded
MAX_GAP_SECONDS = 1.0  # longest allowed silence between inbound SCO packets
MAX_BAD_FRACTION = 0.05  # bad-status packets as a share of all inbound packets
MIN_DELIVERY_FRACTION = 0.5  # inbound and outbound bytes versus the nominal rate
SILENCE_FLOOR_RMS = 200.0  # int16 LSB (about -44 dBFS), per 100 ms window
MIN_COVERAGE = 0.8  # inbound audio span versus the length of the call itself
MAX_SCO_LINK_UPS = 2  # in-band ringing may need one link before the answer and one after; more is a loop
MAX_OUT_QUEUE_PACKETS = 80  # about 0.6 s of queued outbound audio; more means the echo delay is drifting
MIN_SIGNAL_WINDOWS = 3  # 100 ms windows above the floor, after the beep period
BEEP_SECONDS = 1.0


@dataclasses.dataclass
class CallMetrics:
    codec: str = ""
    sco_up: bool = False
    link_type: str = ""
    air_mode: str = ""
    alt_settings_after_open: list = dataclasses.field(default_factory=list)
    in_packets: int = 0
    in_bytes: int = 0
    in_bad_status: int = 0
    in_iso_errors: int = 0  # per-isochronous-packet errors reported by the USB layer; informational
    in_units: int = 0
    in_resyncs: int = 0
    in_seq_gaps: int = 0
    in_dropped_bytes: int = 0
    longest_gap_s: float = 0.0
    audio_seconds: float = 0.0
    call_seconds: float = 0.0  # from call-active to the end of the call
    sco_ups: int = 0
    sco_downs: int = 0
    link_problems: list = dataclasses.field(default_factory=list)
    accept_error: str | None = None
    out_queue_max: int = 0
    decode_failed: bool = False
    nominal_bytes_per_s: int = 0
    out_completed: int = 0
    out_packet_data_size: int = 0
    signal_windows_total: int = 0
    signal_windows_above: int = 0
    signal_max_rms: float = 0.0
    hf_loop_alive: bool = False
    hf_failures: list = dataclasses.field(default_factory=list)
    call_failure: str | None = None


@dataclasses.dataclass
class Verdict:
    passed: bool
    first_failure: str | None
    checks: list  # [(name, ok, detail)]


def evaluate(m):
    checks = []

    def add(name, ok, detail):
        checks.append((name, bool(ok), detail))

    add("esco_link_up", m.sco_up and m.link_type == "ESCO", f"link_type={m.link_type or 'none'} air_mode={m.air_mode or 'none'} accept_error={m.accept_error or 'none'}")

    alt = m.alt_settings_after_open[-1] if m.alt_settings_after_open else None
    add("codec_and_alt_setting_logged", m.codec and alt is not None and alt[1] != 0,
        f"codec={m.codec or 'none'} usb_alt_setting={alt[1] if alt else 'none'}")

    bad_fraction = m.in_bad_status / m.in_packets if m.in_packets else 1.0
    delivered = m.in_bytes / (m.nominal_bytes_per_s * m.audio_seconds) if m.audio_seconds > 0 and m.nominal_bytes_per_s else 0.0
    # The gap, the span and the counts all cover the call window only (call-active to call end), and the
    # gap includes the time before the first and after the last packet, so a link that dies mid-call fails.
    covered = m.call_seconds > 0 and m.audio_seconds >= MIN_COVERAGE * m.call_seconds
    add("inbound_continuous",
        m.in_packets > 0 and m.audio_seconds >= MIN_AUDIO_SECONDS and covered and m.longest_gap_s <= MAX_GAP_SECONDS
        and bad_fraction <= MAX_BAD_FRACTION and delivered >= MIN_DELIVERY_FRACTION,
        f"packets={m.in_packets} bad_status={m.in_bad_status} iso_errors={m.in_iso_errors} "
        f"longest_gap={m.longest_gap_s * 1000:.0f}ms audio={m.audio_seconds:.1f}s of call={m.call_seconds:.1f}s "
        f"delivered={delivered:.2f}")

    dropped = m.in_dropped_bytes / m.in_bytes if m.in_bytes else 0.0
    framing_ok = m.codec != "msbc" or (m.in_units > 0 and dropped <= MAX_BAD_FRACTION)
    add("inbound_framing", framing_ok,
        f"units={m.in_units} resyncs={m.in_resyncs} seq_gaps={m.in_seq_gaps} dropped_bytes={m.in_dropped_bytes}"
        if m.codec == "msbc" else "not applicable to CVSD")

    add("inbound_signal", not m.decode_failed and m.signal_windows_above >= MIN_SIGNAL_WINDOWS,
        "decode failed" if m.decode_failed else
        f"windows_above_floor={m.signal_windows_above}/{m.signal_windows_total} max_rms={m.signal_max_rms:.0f}")

    expected_out = (m.call_seconds * m.nominal_bytes_per_s / m.out_packet_data_size) if m.out_packet_data_size else 0
    add("outbound_completed_by_usb", m.out_completed > 0 and expected_out > 0 and m.out_completed >= MIN_DELIVERY_FRACTION * expected_out,
        f"completed={m.out_completed} expected_about={expected_out:.0f}")

    add("sco_link_sane", 0 < m.sco_ups <= MAX_SCO_LINK_UPS and not m.link_problems,
        f"ups={m.sco_ups} downs={m.sco_downs} problems={m.link_problems or 'none'}")

    add("outbound_queue_bounded", m.out_queue_max <= MAX_OUT_QUEUE_PACKETS,
        f"max_queued_packets={m.out_queue_max}")

    add("hf_loop_alive", m.hf_loop_alive and not m.hf_failures,
        "alive" if m.hf_loop_alive and not m.hf_failures else f"loop_alive={m.hf_loop_alive} failures={m.hf_failures}")

    add("call_handled", m.call_failure is None, m.call_failure or "answered, active, hung up")

    failed = [c for c in checks if not c[1]]
    return Verdict(not failed, failed[0][0] if failed else None, checks)


def result_record(verdict, metrics, heard_beep, heard_echo, version):
    """JSON-safe record: no audio, no phone numbers, no Bluetooth addresses."""
    return {
        "version": version,
        "verdict": "PASS" if verdict.passed else "FAIL",
        "first_failure": verdict.first_failure,
        "checks": {name: ok for name, ok, _ in verdict.checks},
        "codec": metrics.codec,
        "link_type": metrics.link_type,
        "usb_alt_setting": metrics.alt_settings_after_open[-1][1] if metrics.alt_settings_after_open else None,
        "framing": {"units": metrics.in_units, "resyncs": metrics.in_resyncs, "seq_gaps": metrics.in_seq_gaps,
                    "dropped_bytes": metrics.in_dropped_bytes},
        "sco_link_ups": metrics.sco_ups,
        "sco_link_downs": metrics.sco_downs,
        "call_seconds": round(metrics.call_seconds, 1),
        "operator_heard_beep": heard_beep,
        "operator_heard_own_voice": heard_echo,
        # The automatic verdict cannot hear. None: nobody answered; False: a person said no to either question.
        "confirmed_by_ear": None if heard_beep is None or heard_echo is None else bool(heard_beep and heard_echo),
    }


def dumps(record):
    return json.dumps(record, indent=2, sort_keys=True)
