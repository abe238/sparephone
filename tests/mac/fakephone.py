"""A scriptable iPhone for the session tests: an audio gateway on Bumble's virtual controller.

`FakeIphone` is a `hfp.AgProtocol` that records every AT command it receives (`at_log`), keeps a call list and
the indicators in step with it, and can misbehave on purpose (raw lines, withheld or missing replies, stray
status codes). `PhoneRig` wires two virtual controllers together: the Mac's device and the phone's device.

Nothing here touches USB or a radio. Every number is a made-up 555-01xx number.
"""
import asyncio

from sparephone.macbt import runtime

runtime.add_probe_path()
from probe import boot  # noqa: E402

boot.ensure_vendor()

from bumble import hci, hfp, rfcomm  # noqa: E402
from bumble.controller import Controller  # noqa: E402
from bumble.core import PhysicalTransport  # noqa: E402
from bumble.device import Device  # noqa: E402
from bumble.hci import Address  # noqa: E402
from bumble.host import Host  # noqa: E402
from bumble.link import LocalLink  # noqa: E402
from bumble.transport.common import AsyncPipeSink  # noqa: E402

CI = hfp.CallInfo
DIR_IN, DIR_OUT = hfp.CallInfoDirection.MOBILE_TERMINATED_CALL, hfp.CallInfoDirection.MOBILE_ORIGINATED_CALL
ST = hfp.CallInfoStatus


def ag_configuration():
    return hfp.AgConfiguration(
        supported_ag_features=[hfp.AgFeature.ENHANCED_CALL_STATUS, hfp.AgFeature.REJECT_CALL],
        supported_ag_indicators=[hfp.AgIndicatorState.service(), hfp.AgIndicatorState.call(),
                                 hfp.AgIndicatorState.callsetup(), hfp.AgIndicatorState.callheld()],
        supported_hf_indicators=[], supported_ag_call_hold_operations=[],
        supported_audio_codecs=[hfp.AudioCodec.CVSD])


class FakeIphone(hfp.AgProtocol):
    def __init__(self, dlc, config, rig, initial_calls=()):
        super().__init__(dlc, config)
        self.rig = rig
        self.at_log = []              # every complete AT command received, as text
        self.dtmf = []
        self.dialed = []
        self.withheld = {}            # command prefix -> how many replies to hold back (OK only)
        self.muted = {}               # command prefix -> how many commands to ignore completely
        self.held_oks = []
        self.hold_rows_after = None   # a CLCC reply sends this many rows now; the rest wait for release_held_oks
        self.held_lines = []
        self.accept_dial = True
        self.nocarrier_before_clcc = False
        self.before_ok = {}           # command prefix -> callable run after the lines and before the OK
        self.clcc_extra_lines = []    # raw lines sent inside a CLCC reply
        self._current = None
        self._raw = bytearray()
        self.calls = list(initial_calls)
        for state in self.ag_indicators:    # the AT+CIND? read must already agree with the call list
            state.current_status = self._wanted(state.indicator)

    # ----- the phone's own view -----

    def _wanted(self, kind):
        call = 1 if any(c.status in (ST.ACTIVE, ST.HELD) for c in self.calls) else 0
        setup = 0
        for c in self.calls:
            if c.status in (ST.INCOMING, ST.WAITING):
                setup = 1
            elif c.status == ST.DIALING:
                setup = max(setup, 2)
            elif c.status == ST.ALERTING:
                setup = max(setup, 3)
        # HFP: 1 is a held call next to an active one, 2 a held call alone
        held = 0 if not any(c.status == ST.HELD for c in self.calls) else 1 if any(c.status == ST.ACTIVE for c in self.calls) else 2
        return {hfp.AgIndicator.SERVICE: 1, hfp.AgIndicator.CALL: call, hfp.AgIndicator.CALL_SETUP: setup,
                hfp.AgIndicator.CALL_HELD: held}.get(kind, 0)

    def sync(self):
        """Send a +CIEV for every indicator that no longer matches the call list."""
        for state in self.ag_indicators:
            wanted = self._wanted(state.indicator)
            if state.current_status != wanted:
                self.update_ag_indicator(state.indicator, wanted)

    def _free_index(self):
        used = {c.index for c in self.calls}
        return next(i for i in range(1, 8) if i not in used)

    def _add(self, direction, status, number, number_type=None):
        if number_type is None and number:
            number_type = 145 if number.startswith("+") else 129
        call = CI(index=self._free_index(), direction=direction, status=status, mode=hfp.CallInfoMode.VOICE,
                  multi_party=hfp.CallInfoMultiParty.NOT_IN_CONFERENCE, number=number or None, type=number_type)
        self.calls.append(call)
        return call

    # ----- scripted events -----

    def ring(self, number="+12065550101", *, clip_before_ring=False, clip_delay=0.03, in_clcc=True):
        """A call comes in. `in_clcc=False` leaves the number out of the CLCC list (only +CLIP carries it)."""
        call = self._add(DIR_IN, ST.INCOMING, number if in_clcc else None,
                         (145 if number.startswith("+") else 129) if in_clcc and number else None)
        self.sync()
        clip = hfp.CallLineIdentification(number=number, type=145 if number.startswith("+") else 129) if number else None

        async def send():
            if clip_before_ring and clip:
                self.send_cli_notification(clip)
                await asyncio.sleep(clip_delay)
            self.send_ring()
            if not clip_before_ring and clip:
                await asyncio.sleep(clip_delay)
                self.send_cli_notification(clip)

        asyncio.ensure_future(send())
        return call

    def answer_on_handset(self):
        for c in self.calls:
            if c.status in (ST.INCOMING, ST.WAITING):
                c.status = ST.ACTIVE
        self.sync()

    def start_outgoing_on_handset(self, number="+12065550102"):
        call = self._add(DIR_OUT, ST.DIALING, number)
        self.sync()
        return call

    def remote_ringing(self):
        for c in self.calls:
            if c.status == ST.DIALING:
                c.status = ST.ALERTING
        self.sync()

    def remote_answers(self):
        for c in self.calls:
            if c.direction == DIR_OUT and c.status in (ST.DIALING, ST.ALERTING):
                c.status = ST.ACTIVE
        self.sync()

    def remote_hangup(self):
        self.calls.clear()
        self.sync()

    def raw(self, data):
        self.dlc.write(data.decode("latin-1") if isinstance(data, (bytes, bytearray)) else data)

    def send_status(self, code):
        self.send_response(code)

    def release_held_oks(self):
        for line in self.held_lines:
            self.send_response(line)
        self.held_lines.clear()
        for _ in self.held_oks:
            hfp.AgProtocol.send_ok(self)
        self.held_oks.clear()

    def withhold_ok(self, prefix, count=1):
        self.withheld[prefix] = count

    def mute(self, prefix, count=10 ** 6):
        self.muted[prefix] = count

    def count(self, prefix):
        return sum(1 for c in self.at_log if c.startswith(prefix))

    # ----- the AT side -----

    def _read_at(self, data):
        self._raw.extend(data)
        while b"\r" in self._raw:
            end = self._raw.index(b"\r")
            cmd = bytes(self._raw[:end]).decode("ascii", "replace")
            del self._raw[:end + 1]
            self.at_log.append(cmd)
            for prefix, n in list(self.muted.items()):
                if n > 0 and cmd.startswith(prefix):
                    self.muted[prefix] = n - 1
                    cmd = None
                    break
            if cmd is None:
                continue
            self._current = cmd
            try:
                super()._read_at(cmd.encode("ascii", "replace") + b"\r")
            finally:
                self._current = None

    def send_ok(self):
        cmd = self._current or ""
        for prefix, n in list(self.withheld.items()):
            if n > 0 and cmd.startswith(prefix):
                self.withheld[prefix] = n - 1
                self.held_oks.append(cmd)
                return
        hook = next((fn for prefix, fn in self.before_ok.items() if cmd.startswith(prefix)), None)
        if hook is not None:
            hook()
        super().send_ok()

    def _on_a(self):
        for c in self.calls:
            if c.status in (ST.INCOMING, ST.WAITING):
                c.status = ST.ACTIVE
                break
        self.sync()
        self.send_ok()

    def _on_d(self, number):
        text = number.decode() if isinstance(number, (bytes, bytearray)) else str(number)
        self.dialed.append(text)
        if not self.accept_dial:
            self.send_error()
            return
        self._add(DIR_OUT, ST.DIALING, text.rstrip(";"))
        self.sync()
        self.send_ok()

    def _on_chup(self):
        self.calls.clear()
        self.sync()
        self.send_ok()

    def _on_vts(self, digit):
        self.dtmf.append(digit.decode() if isinstance(digit, (bytes, bytearray)) else str(digit))
        self.send_ok()

    def _on_clcc(self):
        if self.nocarrier_before_clcc:
            self.send_response("NO CARRIER")
        for position, c in enumerate(self.calls):
            number = f',"{c.number}"' if c.number is not None else ""
            kind = f",{c.type}" if c.type is not None and c.number is not None else ""
            send = self.send_response
            if self.hold_rows_after is not None and position >= self.hold_rows_after:
                send = self.held_lines.append
            send(f"+CLCC: {c.index},{c.direction.value},{c.status.value},{c.mode.value},"
                 f"{c.multi_party.value}{number}{kind}")
        for line in self.clcc_extra_lines:
            self.send_response(line)
        self.send_ok()


class PhoneRig:
    """Two virtual controllers on one LocalLink: `mac` (the Device the service drives) and `phone`."""

    MAC = "F1:F1:F1:F1:F1:F1"
    PHONE = "F2:F2:F2:F2:F2:F2"

    def __init__(self):
        link = LocalLink()
        self.ctrl_mac = Controller("mac", link=link, public_address=self.MAC)
        self.ctrl_phone = Controller("phone", link=link, public_address=self.PHONE)
        self.mac = Device(name="mac", address=Address(self.MAC), host=Host(self.ctrl_mac, AsyncPipeSink(self.ctrl_mac)))
        self.mac.classic_enabled = True
        self.mac.classic_accept_any = False
        self.phone = Device(name="phone", address=Address(self.PHONE),
                            host=Host(self.ctrl_phone, AsyncPipeSink(self.ctrl_phone)))
        self.phone.classic_enabled = True
        self.phone.classic_accept_any = False
        self.mac_address = Address(f"{self.MAC}/P")
        self.phone_address = Address(f"{self.PHONE}/P")
        self.initial_calls = []
        self.iphones = []
        self.mac_channel = None       # the RFCOMM channel of the Mac's hands-free record (set by the steps)
        self.accept_task = None
        self.config = ag_configuration()

    @property
    def iphone(self):
        return self.iphones[-1] if self.iphones else None

    async def start(self):
        await self.phone.power_on()

        def on_dlc(dlc):
            self.iphones.append(FakeIphone(dlc, ag_configuration(), self, list(self.initial_calls)))

        channel = rfcomm.Server(self.phone).listen(on_dlc)
        self.phone.sdp_service_records = {0x00010001: hfp.make_ag_sdp_records(0x00010001, channel, self.config)}

    def listen(self, timeout=30):
        """The phone pages back: wait for the Mac's page (so the Mac's connect succeeds)."""
        self.accept_task = asyncio.ensure_future(self.phone.accept(self.mac_address, timeout=timeout))
        return self.accept_task

    def keep_listening(self):
        """Stay ready for every page of the Mac (several attempts in a row)."""
        async def forever():
            while True:
                try:
                    await self.phone.accept(self.mac_address, timeout=30)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(0.01)

        self.listen_task = asyncio.ensure_future(forever())
        return self.listen_task

    async def stop(self):
        for task in (self.accept_task, getattr(self, "listen_task", None)):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def connect_in(self, open_dlc=True):
        """The phone pages the Mac (the Mac's own connect has to lose or fail)."""
        connection = await self.phone.connect(self.mac_address, transport=PhysicalTransport.BR_EDR)
        if open_dlc:
            asyncio.ensure_future(self._open_dlc(connection))
        return connection

    async def _open_dlc(self, connection):
        mux = await rfcomm.Client(connection).start()
        dlc = await mux.open_dlc(self.mac_channel)
        self.iphones.append(FakeIphone(dlc, ag_configuration(), self, list(self.initial_calls)))

    async def drop_link(self):
        for connection in list(self.phone.connections.values()):
            await self.phone.disconnect(connection, hci.HCI_REMOTE_USER_TERMINATED_CONNECTION_ERROR)

    def esco_request(self):
        """The phone asks the Mac for an eSCO link (what a phone does when a call goes live)."""
        connection = next(iter(self.phone.connections.values()))
        params = hfp.ESCO_PARAMETERS[hfp.DefaultCodecParameters.ESCO_CVSD_S4]
        return asyncio.ensure_future(self.phone.send_command(
            hci.HCI_Enhanced_Setup_Synchronous_Connection_Command(connection_handle=connection.handle,
                                                                  **params.asdict())))
