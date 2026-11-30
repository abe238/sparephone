"""Hands-free unit: AT allowlist, hardened HfProtocol, eSCO parameters and the call state machine.

There is no code path in this program that builds a dial string. Every AT command goes through
check_at(), which accepts only the exact commands listed in ALLOWED_AT.

Portions of this file are adapted from Google's Bumble (bumble/hfp.py and examples/run_hfp_handsfree.py, tag
v0.0.237; Apache License 2.0, Copyright Google LLC) and modified: the hands-free configuration, the choice of eSCO
parameters per codec follow Bumble's example. See NOTICE and LICENSE.bumble.
"""
import asyncio
import dataclasses
import logging
import re

from probe import boot

boot.ensure_vendor()

from bumble import hci, hfp  # noqa: E402

log = logging.getLogger("probe.hf")

# Full-match patterns only. ATD, AT+BLDN, AT+BVRA, AT+CHLD and everything else are rejected.
ALLOWED_AT = tuple(
    re.compile(p)
    for p in (
        r"AT\+BRSF=\d{1,5}",
        r"AT\+BAC=[12](,[12])?",
        r"AT\+CIND=\?",
        r"AT\+CIND\?",
        r"AT\+CMER=3,,,1",
        r"AT\+BCS=[12]",
        r"ATA",
        r"AT\+CHUP",
        r"AT\+VGS=(1[0-5]|[0-9])",
    )
)


class DisallowedAtCommand(Exception):
    pass


def check_at(cmd):
    if not isinstance(cmd, str) or not any(p.fullmatch(cmd) for p in ALLOWED_AT):
        raise DisallowedAtCommand("AT command is not on the allowlist")
    return cmd


MAX_AT_BUFFER = 4096
CIND_MAX_RANGE = 16
_RANGE = re.compile(rb"(\d+)\s*-\s*(\d+)")


def cind_ranges_ok(buffered):
    """Reject +CIND ranges wide enough to make HfProtocol build a huge list (hfp.py initiate_slc)."""
    for line in bytes(buffered).split(b"\r\n"):
        if b"+CIND:" in line:
            for lo, hi in _RANGE.findall(line):
                if len(lo) > 4 or len(hi) > 4 or int(hi) - int(lo) > CIND_MAX_RANGE:
                    return False
    return True


MAX_INDICATORS = 16
MAX_QUEUED = 64  # per queue; a peer that outruns the consumer by this much is flooding
MAX_ROUTED = 32  # response lines accepted for one command
COMMAND_TOTAL_FACTOR = 4  # a command's overall deadline is this many times its per-line timeout
_CIND_VALUE = re.compile(rb"\d{1,4}(-\d{1,4})?")  # plain digits only: int() also accepts "2_000_000_000"


def cind_response_ok(response):
    """Validate the PARSED +CIND test response the way HfProtocol.initiate_slc will consume it.

    The raw-bytes pre-check cannot see what Bumble's tokenizer and int() will make of a line
    (it strips spaces and accepts underscores), so the parsed form is what gets checked.
    """
    params = response.parameters
    if not isinstance(params, list) or len(params) > MAX_INDICATORS:
        return False
    for indicator in params:
        if not (isinstance(indicator, list) and len(indicator) >= 2 and isinstance(indicator[0], bytes)
                and isinstance(indicator[1], list) and len(indicator[1]) <= MAX_INDICATORS):
            return False
        for value in indicator[1]:
            if not isinstance(value, bytes) or not _CIND_VALUE.fullmatch(value):
                return False
            parts = value.split(b"-")
            if len(parts) == 2 and int(parts[1]) - int(parts[0]) > CIND_MAX_RANGE:
                return False
    return True


def expected_code(command):
    """The response code a pending command's data lines carry ('AT+CIND=?' -> '+CIND'), or None."""
    match = re.match(r"AT(\+[A-Z]+)", command or "")
    return match.group(1) if match else None


class HardenedHf(hfp.HfProtocol):
    """HfProtocol with an AT allowlist, a capped read buffer and a +CIND range cap.

    Any violation sets self.failure, ends the run loop and is reported as a FAIL by the verdict.

    A subclass may change five things and nothing else: `check` (the allowlist), `_vet` (a per-line
    check that runs after parsing and before routing), `_route_code` (which data code a pending
    command may carry), `_routes_status` (whether a status code answers the pending command) and execute_command's `total` deadline. The defaults are the probe's own.
    """

    check = staticmethod(check_at)

    def __init__(self, dlc, configuration):
        self.failure = None
        self.hangup_on_fail = False  # set by CallSession once a call is (or may be) up
        self.chup_sent = False
        self.offered_codec = None  # last +BCS the AG sent, before our AT+BCS answer is processed
        self._routed = 0
        super().__init__(dlc, configuration)

    @property
    def negotiated_codec(self):
        """The codec the AG just selected. active_codec only changes after the AT+BCS OK is consumed,
        which can come after the eSCO request, so the +BCS line itself is the better source."""
        if self.offered_codec in self.supported_audio_codecs:
            return self.offered_codec
        return self.active_codec

    async def execute_command(self, cmd, timeout=1.0, response_type=hfp.AtResponseType.NONE, total=None):
        self.check(cmd)
        self._routed = 0
        # The per-line timeout restarts on every response line; the overall deadline does not.
        return await asyncio.wait_for(
            super().execute_command(cmd, timeout, response_type=response_type),
            timeout * COMMAND_TOTAL_FACTOR if total is None else total,
        )

    def _vet(self, raw, response):
        """Hook for a subclass: return None to accept the parsed line, or a short fixed reason to trip the guard.
        An exception raised here also trips the guard. The reason must never contain peer bytes."""
        return None

    def _route_code(self, cmd):
        """The data code a pending command may carry (the probe's rule); a subclass may widen it."""
        return expected_code(cmd)

    def _routes_status(self, cmd, code):
        """Whether a status code (OK, ERROR, BUSY, NO CARRIER...) answers the pending command; the base says yes."""
        return code in hfp.STATUS_CODES

    def send_chup_once(self):
        """Write AT+CHUP without waiting for an answer (used when the reader can no longer be trusted)."""
        if self.chup_sent:
            return
        self.chup_sent = True
        try:
            self.dlc.write(self.check("AT+CHUP") + "\r")
        except Exception:  # the link may already be gone
            pass

    def _fail(self, reason):
        if self.failure is None:
            self.failure = reason
            log.error("HF guard tripped: %s", reason)
            if self.hangup_on_fail:
                self.send_chup_once()  # never leave a cellular call up because the guard tripped
        self.read_buffer.clear()
        self.unsolicited_queue.put_nowait(None)
        try:
            asyncio.get_running_loop().create_task(self._drop_link())
        except RuntimeError:
            pass

    async def _drop_link(self):
        try:
            if self.chup_sent:
                await asyncio.sleep(0.5)  # let the hang-up leave before the channel closes
            await asyncio.wait_for(self.dlc.disconnect(), 3)
        except Exception:  # best effort
            pass

    def _read_at(self, data):
        if self.failure:
            return
        if len(self.read_buffer) + len(data) > MAX_AT_BUFFER:
            return self._fail("AT read buffer cap exceeded")
        self.read_buffer.extend(data)
        if not cind_ranges_ok(self.read_buffer):
            return self._fail("+CIND range too wide")
        while self.read_buffer:
            header = self.read_buffer.find(b"\r\n")
            trailer = self.read_buffer.find(b"\r\n", header + 2) if header != -1 else -1
            if header == -1 or trailer == -1:
                return
            raw = bytes(self.read_buffer[header + 2 : trailer])
            del self.read_buffer[: trailer + 2]  # consume first, so one bad line cannot wedge the reader
            try:
                response = hfp.AtResponse.parse_from(raw)
            except Exception:
                return self._fail("unparseable AT response")
            try:
                reason = self._vet(raw, response)
            except Exception:
                reason = "AT response check failed"
            if reason is not None:
                return self._fail(reason)
            # Routing is by EXACT code. Bumble's own test is a substring test, under which a peer line
            # with the code '' or 'A' (substrings of 'ATA') would count as the answer to any command.
            if self.pending_command and (
                self._routes_status(self.pending_command, response.code) or response.code == self._route_code(self.pending_command)
            ):
                if self.pending_command == "AT+CIND=?" and response.code == "+CIND" and not cind_response_ok(response):
                    return self._fail("+CIND range too wide")
                self._routed += 1
                if self._routed > MAX_ROUTED or self.response_queue.qsize() >= MAX_QUEUED:
                    return self._fail("too many response lines for one command")
                self.response_queue.put_nowait(response)
            else:
                if response.code == "+BCS":
                    self._note_offered_codec(response)
                if self.unsolicited_queue.qsize() >= MAX_QUEUED:
                    return self._fail("unsolicited queue cap exceeded")
                self.unsolicited_queue.put_nowait(response)

    def _note_offered_codec(self, response):
        try:
            self.offered_codec = hfp.AudioCodec(int(response.parameters[0]))
        except (ValueError, IndexError, TypeError):
            pass


def hf_configuration(codec):
    """codec: 'msbc' offers mSBC and CVSD; 'cvsd' forces CVSD only (no codec negotiation at all).

    Not advertised on purpose: three-way calling, enhanced call control, voice recognition,
    HF indicators. Each would make HfProtocol send an AT command that is not on the allowlist.
    """
    features = [hfp.HfFeature.REMOTE_VOLUME_CONTROL, hfp.HfFeature.ESCO_S4_SETTINGS_SUPPORTED]
    if codec == "msbc":
        features.append(hfp.HfFeature.CODEC_NEGOTIATION)
        codecs = [hfp.AudioCodec.MSBC, hfp.AudioCodec.CVSD]
    else:
        codecs = [hfp.AudioCodec.CVSD]
    return hfp.HfConfiguration(
        supported_hf_features=features, supported_hf_indicators=[], supported_audio_codecs=codecs
    )


# --- eSCO parameters ---------------------------------------------------------------------

# Bumble's T2 set assumes the controller transcodes mSBC (MSBC coding on the air, linear PCM at HCI).
# We do the codec on the host, so the air coding must be TRANSPARENT and the host data path carries
# the 60-byte coded units. Fields changed from ESCO_MSBC_T2, checked on 2026-11-27 against the
# BT_CODEC_TRANSPARENT branch of hci_enhanced_setup_sync in the Linux kernel's net/bluetooth/hci_conn.c
# (NOT verified on the RTL8761BU):
#   transmit/receive coding format   MSBC          -> TRANSPARENT
#   input/output coding format       LINEAR_PCM    -> TRANSPARENT
#   input/output bandwidth           32000         -> 8000
# The bandwidth change matters: 32000 is the PCM rate of a controller that transcodes. With transparent
# air data the host path carries the same 8000 bytes per second as the air link, and a controller may
# reject a host rate four times the air rate. Everything else (packet types, latency 0x000D,
# retransmission effort, 60-byte frames) is T2. The transport unit size stays 0: the kernel sets it
# to 1 only when the data path is not HCI, and here the data path is HCI.
_T2 = hfp.ESCO_PARAMETERS[hfp.DefaultCodecParameters.ESCO_MSBC_T2]
ESCO_MSBC_TRANSPARENT = dataclasses.replace(
    _T2,
    transmit_coding_format=hci.CodingFormat(hci.CodecID.TRANSPARENT),
    receive_coding_format=hci.CodingFormat(hci.CodecID.TRANSPARENT),
    input_coding_format=hci.CodingFormat(hci.CodecID.TRANSPARENT),
    output_coding_format=hci.CodingFormat(hci.CodecID.TRANSPARENT),
    input_bandwidth=8000,
    output_bandwidth=8000,
)
CHANGED_ESCO_FIELDS = (
    "transmit_coding_format",
    "receive_coding_format",
    "input_coding_format",
    "output_coding_format",
    "input_bandwidth",
    "output_bandwidth",
)


def pick_esco(link_type, active_codec):
    """Return (params, transparent) for an incoming synchronous connection request."""
    if link_type == hci.HCI_Connection_Complete_Event.LinkType.SCO:
        return hfp.ESCO_PARAMETERS[hfp.DefaultCodecParameters.SCO_CVSD_D1], False
    if active_codec == hfp.AudioCodec.MSBC:
        return ESCO_MSBC_TRANSPARENT, True
    return hfp.ESCO_PARAMETERS[hfp.DefaultCodecParameters.ESCO_CVSD_S4], False


def accept_sco(connection, params, transparent, on_done=None, force_legacy=False):
    """Send the accept command. Returns the command name used, or None if the controller supports neither.

    The controller's answer arrives later; on_done(name, error) is called with None for success or the
    exception (carrying the HCI status) for a rejection. Nothing is left as an unobserved task.
    """
    host = connection.device.host
    if not force_legacy and host.supports_command(hci.HCI_ENHANCED_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND):
        cmd = hci.HCI_Enhanced_Accept_Synchronous_Connection_Request_Command(
            bd_addr=connection.peer_address, **params.asdict()
        )
        name = "enhanced"
    elif host.supports_command(hci.HCI_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND):
        # The legacy command takes its air mode from voice_setting: it must say transparent too.
        air = (
            hci.VoiceSetting.AirCodingFormat.TRANSPARENT_DATA
            if transparent
            else hci.VoiceSetting.AirCodingFormat.CVSD
        )
        cmd = hci.HCI_Accept_Synchronous_Connection_Request_Command(
            bd_addr=connection.peer_address,
            transmit_bandwidth=params.transmit_bandwidth,
            receive_bandwidth=params.receive_bandwidth,
            max_latency=params.max_latency,
            voice_setting=int(
                hci.VoiceSetting(
                    air_coding_format=air,
                    input_sample_size=hci.VoiceSetting.InputSampleSize.SIZE_16_BITS,
                    input_data_format=hci.VoiceSetting.InputDataFormat.TWOS_COMPLEMENT,
                )
            ),
            retransmission_effort=params.retransmission_effort,
            packet_type=params.packet_type,
        )
        name = "legacy"
    else:
        return None
    task = asyncio.ensure_future(connection.cancel_on_disconnection(connection.device.send_async_command(cmd)))

    def report(done):
        if done.cancelled():
            return
        error = done.exception()
        if error is not None:
            log.error("synchronous connection accept (%s) rejected: %s", name, describe_error(error))
        if on_done is not None:
            on_done(name, error)

    task.add_done_callback(report)
    return name


def describe_error(error):
    """The HCI status of a rejected command, as text, without anything else the exception may carry."""
    code = getattr(error, "error_code", None)
    return f"{type(error).__name__} status={code if code is not None else 'unknown'}"


# --- call state machine ---------------------------------------------------------------------


class CallFailure(Exception):
    pass


@dataclasses.dataclass
class CallOutcome:
    vgs_ok: bool = False
    rings: int = 0
    ata_sent: bool = False
    answered: bool = False
    active: bool = False
    hung_up: bool = False
    call_seconds: float = 0.0
    failure: str | None = None


class CallSession:
    """Waits for one incoming call, answers it after the second RING, ends it after max_call seconds."""

    def __init__(self, hf, hf_task, *, wait_incoming=180.0, max_call=60.0, answer_after_rings=2,
                 volume=15, on_active=None, on_end=None, stop_event=None, loop_time=None):
        self.hf = hf
        self.hf_task = hf_task
        self.wait_incoming = wait_incoming
        self.max_call = max_call
        self.answer_after_rings = answer_after_rings
        self.volume = volume
        self.on_active = on_active
        self.on_end = on_end
        self.stop_event = stop_event or asyncio.Event()
        self.rings = 0
        self.call_active = False
        self.call_setup = 0
        self.changed = asyncio.Event()
        self.out = CallOutcome()
        self.now = loop_time or asyncio.get_running_loop().time
        hf.on(hf.EVENT_RING, self._on_ring)
        hf.on(hf.EVENT_AG_INDICATOR, self._on_indicator)

    def _on_ring(self):
        self.rings += 1
        self.changed.set()

    def _on_indicator(self, state):
        if state.indicator == hfp.AgIndicator.CALL:
            self.call_active = state.current_status == 1
            if self.call_active:
                self.hf.hangup_on_fail = True
        elif state.indicator == hfp.AgIndicator.CALL_SETUP:
            self.call_setup = state.current_status
            if state.current_status == 0 and not self.call_active:
                self.rings = 0  # a call that ended before it was answered must not count toward the next one
        self.changed.set()

    def _read_initial(self):
        for state in self.hf.ag_indicators:
            self._on_indicator(state)

    async def _wait(self, predicate, timeout, what):
        deadline = self.now() + timeout
        while not predicate():
            if self.hf.failure:
                raise CallFailure(f"HF guard: {self.hf.failure}")
            if self.hf_task.done():
                raise CallFailure("HF protocol loop ended")
            if self.stop_event.is_set():
                raise CallFailure("stopped by operator")
            remaining = deadline - self.now()
            if remaining <= 0:
                return False
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), min(remaining, 0.25))
            except asyncio.TimeoutError:
                pass
        return True

    async def run(self):
        out = self.out
        try:
            self._read_initial()
            if self.call_active or self.call_setup:
                raise CallFailure("a call is already in progress on the phone; refusing to take it over")
            try:
                await self.hf.execute_command(f"AT+VGS={self.volume}", timeout=5.0)
                out.vgs_ok = True
            except Exception as error:
                log.warning("AT+VGS=%d failed: %s", self.volume, type(error).__name__)
            if not await self._wait(lambda: self.rings >= self.answer_after_rings, self.wait_incoming, "ring"):
                raise CallFailure("no incoming call within the wait window")
            out.rings = self.rings
            out.ata_sent = True  # set before sending: a timed-out ATA may still have answered the call
            self.hf.hangup_on_fail = True
            await self.hf.execute_command("ATA", timeout=5.0)
            out.answered = True
            if not await self._wait(lambda: self.call_active, 10.0, "active"):
                raise CallFailure("call did not become active after ATA")
            out.active = True
            started = self.now()
            if self.on_active:
                self.on_active()
            try:
                await self._wait(lambda: not self.call_active, self.max_call, "call")
            finally:
                out.call_seconds = self.now() - started
                if self.on_end:
                    self.on_end()
        except CallFailure as error:
            out.failure = str(error)
        except Exception as error:
            out.failure = f"{type(error).__name__} during call handling"
        finally:
            await self._hang_up()
        return out

    async def _hang_up(self):
        # Only hang up a call that is (or may be) still up; if the caller already ended it, leave it.
        if not (self.call_active or (self.out.ata_sent and not self.out.active)):
            return
        if getattr(self.hf, "chup_sent", False):
            self.out.hung_up = True  # the guard already sent it
            return
        if self.hf.failure:
            # The reader is shut off, so no answer can arrive: write the hang-up and do not wait.
            self.hf.send_chup_once()
            self.out.hung_up = True
            return
        # A finished run() loop does not stop the command path (the dlc sink is _read_at), so still try.
        try:
            await self.hf.execute_command("AT+CHUP", timeout=5.0)
            self.out.hung_up = True
            if not self.hf_task.done():  # a dead run() loop cannot report the call ending
                await self._wait(lambda: not self.call_active, 5.0, "hangup")
        except Exception as error:
            log.warning("AT+CHUP failed: %s", type(error).__name__)
