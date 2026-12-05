"""Phase 1 call audio: silence out, input thrown away. No Bumble import, nothing is ever stored.

The service never speaks or listens in phase 1 (spec 6). What this module provides:

* `SilenceSink.on_packet` is installed as the SCO link's sink. It counts packets and bytes and discards the
  packet. It keeps no buffer, writes nothing and does not look at the payload, so a call's sound cannot be
  saved or leaked from here. The audio tests scan this file's syntax tree for anything that could store data.
* `SilenceSender` paces one silence unit every 7.5 ms into whatever `send` callable it is given.
* `MacAudio` is the handle `audio_prepare` returns (spec 5.5). It is not tied to a link epoch.

CVSD only: a unit is 120 bytes (7.5 ms of 8 kHz 16-bit mono), the same unit the probe's engine uses.
"""
import asyncio
import dataclasses
import logging
import threading
import time

log = logging.getLogger("sparephone.macbt")

CVSD_UNIT_BYTES = 120
UNIT_SECONDS = 0.0075
CATCH_UP_LIMIT = 0.1        # if the clock falls this far behind, re-anchor instead of sending a burst
SILENCE = bytes(CVSD_UNIT_BYTES)


class SilenceSink:
    """The SCO input sink: counts, then discards, unless a bridge (bridge.py) has been attached to it. Then the
    packet also goes to the bridge, whose sink does constant work, keeps a bounded queue and never raises; a bridge
    that fails is retired by itself and this sink goes on counting. Bounded state: two integers and one reference."""

    def __init__(self):
        self.packets = 0
        self.bytes = 0
        self.bridge = None

    def on_packet(self, packet):
        self.packets += 1
        self.bytes += len(packet.data)
        bridge = self.bridge
        if bridge is not None:
            bridge.on_packet(packet)


class SilenceSender:
    """Sends SILENCE on a 7.5 ms clock until stopped, cancelled or `send` raises.

    `send(unit)` is synchronous (Host.send_sco_sdu). The first failure ends the sender and is remembered by
    class name only; the caller sees `ended` and `error`. `clock` and `sleep` are injectable for tests.
    """

    def __init__(self, send, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.send, self.clock, self.sleep = send, clock, sleep
        self.sent = 0
        self.late = 0
        self.stopped = False
        self.ended = False
        self.error = None

    @property
    def running(self):
        return not self.stopped and not self.ended

    def stop(self):
        self.stopped = True

    async def run(self):
        next_time = self.clock()
        try:
            while not self.stopped:
                delay = next_time - self.clock()
                if delay > 0:
                    await self.sleep(delay)
                    if self.stopped:
                        break
                elif -delay > CATCH_UP_LIMIT:
                    self.late += 1
                    next_time = self.clock()
                try:
                    self.send(SILENCE)
                except Exception as error:
                    self.error = type(error).__name__
                    log.warning("sending call silence failed (%s)", self.error)
                    break
                self.sent += 1
                next_time += UNIT_SECONDS
        finally:
            self.ended = True


@dataclasses.dataclass
class MacAudio:
    """The audio handle (spec 5.5). Plain data: the SCO handler owns every decision about it."""
    modules: list = dataclasses.field(default_factory=list)
    prev_source: object = None
    started: bool = False       # an audio link has come up under this handle
    attached: bool = False      # audio_attach returned True
    relinks: int = 0            # incremented at each audio link-up after the first under this handle
    stopped: bool = False
    sender_dead: bool = False   # the sender that served this handle ended (link gone, send failure)
    bridge: object = None       # the bridge audio_attach bound for this handle (bridge.py); None until then
    taps: list = dataclasses.field(default_factory=list, repr=False, compare=False)   # voicemail FarTaps (backend_bumble)
    lock: object = dataclasses.field(default_factory=threading.RLock, repr=False, compare=False)   # attach and stop
