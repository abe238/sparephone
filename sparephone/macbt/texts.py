"""Texts on the Mac backend: the Bumble side (design sections 3.4, 4 and 6).

`Texts` opens the phone's message service lazily, on the first text operation after READY, over the hands-free
link's own RFCOMM multiplexer, and speaks OBEX (obex.py) and MAP (mapc.py) through it. Everything runs on the
`bumble-loop` thread; the backend submits each operation through `MacLoop.submit`.

Rules this file keeps:

* The phone is hostile input. A protocol violation closes the message channel only: it never calls `Link.trip`,
  so it never ends a call or counts toward the hands-free guard (a PN reply naming a channel we did not ask
  for is refused in `open_dlc`, so it cannot replace the hands-free channel in the multiplexer's table). It counts on the texts guard instead, and more
  than 3 in an hour switches texts off until the service restarts (calls go on).
* Nothing the phone sent (a body, a number, a header) is ever put in an exception, a log line or a status field.
  Every message here is fixed text plus class names and counts.
* Bumble's `Multiplexer.open_dlc` always sends `channel << 1`, which is only right when WE started the
  multiplexer. `open_dlc` below sets the direction bit from our role (RFCOMM 5.4; the Linux kernel's `__dlci`).
  It never patches the vendored tree. If upstream Bumble fixes this, delete it.
* One message session at a time (the phone serves one), one operation at a time (an asyncio lock). A job whose
  caller has given up is checked right after the lock and before every request, so a dead caller never holds the
  phone's one session; a session left mid-operation is closed.
"""
import asyncio
import collections
import contextlib
import logging
import time

from . import loop as macloop
from . import mapc, obex

log = logging.getLogger("sparephone")

FOLDERS = ("inbox", "sent", "outbox", "deleted")
MAX_PUSH_BYTES = 8 * 1024
KNOWN_IDS = 500                      # the service keeps the last 500 too
FEATURES_BIT = 0x00080000             # the record asks for our MAP features in Connect

REASON_OFF = "texts are off until the service restarts: the phone keeps sending data the texts guard refuses"
REASON_VIOLATION = "the phone sent data the texts guard refuses; the message channel was closed"
REASON_FORBIDDEN = ("the phone refused message access: turn on Show Notifications for this device in the iPhone's "
                    "Bluetooth settings")
REASON_HELD = "the phone did not open its message service (another device may hold it)"
REASON_PN = "the phone did not answer the request to open its message channel"
REASON_SLOW = "the phone is slow to open its message service; try again"
REASON_TIMEOUT = "the phone did not answer in time"
REASON_CLOSED = "the message channel closed"
REASON_GONE = "the phone no longer has that message"
REASON_NOT_READY = "the phone link is not ready for texts"
REASON_RECORD = "could not read the phone's message service record"
REASON_TOO_BIG = "the text is too large to send"
REASON_NO_MUX = "the phone link has no multiplexer to open a message channel on"


class TextsUnavailable(RuntimeError):
    """Texts cannot be used right now. The text is fixed (it reaches the caller through `detail`). `before_push` is
    true: raised before the first Put byte, nothing was sent. `kind` is one of "", "off", "refused", "held",
    "slow", "gone"."""
    before_push = True

    def __init__(self, text, kind=""):
        super().__init__(text)
        self.refusal_reason, self.kind = text, kind


class TextsGuard:
    """Violations in the last hour. More than 3 switches texts off for good (until restart)."""
    LIMIT, WINDOW = 3, 3600.0

    def __init__(self, clock=time.monotonic):
        self._clock, self._times, self.off = clock, collections.deque(), False

    def _prune(self):
        now = self._clock()
        while self._times and now - self._times[0] > self.WINDOW:
            self._times.popleft()

    def note(self):
        self._prune()
        self._times.append(self._clock())
        if len(self._times) > self.LIMIT:
            self.off = True
        return self.off

    def count(self):
        """Read-only: the service's thread calls this through status() while the loop thread may be in note()."""
        now = self._clock()
        return sum(1 for t in list(self._times) if now - t <= self.WINDOW)


class _Pipe:
    """The DLC's sink and the client's `receive`. The sink never raises (a handler exception would be logged by
    Bumble with a traceback); a flood or unsolicited data becomes a violation that the waiting operation raises."""

    def __init__(self, on_idle_violation, cap=2 * obex.MAX_PACKET):
        self.buf = bytearray()
        self.cap = cap
        self.active = False            # an operation is waiting for the phone
        self.dead = False
        self.violation = None
        self._waiter = None
        self._on_idle_violation = on_idle_violation

    def _wake(self):
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def feed(self, data):
        try:
            if self.dead or self.violation:
                return
            if not self.active:
                self._fail("the phone sent data nobody asked for")
            elif len(self.buf) + len(data) > self.cap:
                self._fail("the phone sent more data than one packet allows")
            else:
                self.buf += data
                self._wake()
        except Exception:
            pass

    def _fail(self, reason):
        self.violation = reason
        self.buf.clear()
        if self.active:
            self._wake()
        else:
            try:
                asyncio.get_running_loop().call_soon(self._on_idle_violation, reason)
            except RuntimeError:
                pass

    def kill(self):
        self.dead = True
        self._wake()

    async def receive(self):
        loop = asyncio.get_running_loop()
        while True:
            if self.violation:
                raise obex.ObexViolation(self.violation)
            if self.buf:
                data = bytes(self.buf)
                self.buf.clear()
                return data
            if self.dead:
                raise obex.ObexClosed()
            fut = self._waiter = loop.create_future()
            try:
                await fut
            finally:
                if self._waiter is fut:
                    self._waiter = None


class _Session:
    def __init__(self, epoch, mux, dlc, pipe, role, packet_timeout, close_wait):
        self.epoch, self.mux, self.dlc, self.pipe, self.role = epoch, mux, dlc, pipe, role
        self.closing = False
        self.client = obex.ObexClient(self.send, pipe.receive, packet_timeout=packet_timeout, abort_wait=close_wait)
        self._packet_timeout = packet_timeout

    async def send(self, data):
        from bumble import rfcomm
        if self.pipe.dead or self.dlc.state != rfcomm.DLC.State.CONNECTED:
            raise obex.ObexClosed()
        self.dlc.write(bytes(data))
        try:
            await asyncio.wait_for(self.dlc.drain(), self._packet_timeout)
        except asyncio.TimeoutError:
            raise obex.ObexTimeout() from None


async def open_dlc(mux, channel, *, timeout=5.0, rx_frame=1000, rx_credits=4):
    """Open `channel` on the multiplexer `mux` with the direction bit of our role. Waits at most `timeout` for the
    phone's reply. On any failure the multiplexer is put back to CONNECTED (Bumble would otherwise stay in OPENING
    and refuse every later open, including the hands-free ones) and a TextsUnavailable is raised."""
    from bumble import core, rfcomm
    state, role = rfcomm.Multiplexer.State, rfcomm.Multiplexer.Role
    if mux.state != state.CONNECTED:
        raise TextsUnavailable(REASON_NO_MUX)
    initiator = mux.role == role.INITIATOR
    dlci = (channel << 1) | (0 if initiator else 1)
    pn = rfcomm.RFCOMM_MCC_PN(dlci=dlci, cl=0xF0, priority=7, ack_timer=0, max_frame_size=rx_frame,
                              max_retransmissions=0, initial_credits=rx_credits)
    mcc = rfcomm.RFCOMM_Frame.make_mcc(mcc_type=rfcomm.MccType.PN, c_r=1, data=bytes(pn))
    mux.open_pn = pn
    result = mux.open_result = asyncio.get_running_loop().create_future()
    mux.change_state(state.OPENING)
    original_pn = mux.on_mcc_pn

    def guarded_pn(c_r, reply):
        # Bumble builds the new DLC from the DLCI in the phone's PN reply and stores it in the table without
        # comparing it to the one we asked for. A reply naming another DLCI (the hands-free one) would replace
        # that live channel with a half-open object and swallow its AT traffic: refuse it before Bumble sees it.
        if not c_r and reply.dlci != dlci:
            log.warning("texts: a PN reply named a channel we did not ask for; ignored")
            return
        original_pn(c_r, reply)

    mux.on_mcc_pn = guarded_pn
    try:
        mux.send_frame(rfcomm.RFCOMM_Frame.uih(c_r=1 if initiator else 0, dlci=0, information=mcc))
        return await asyncio.wait_for(result, timeout)
    except asyncio.TimeoutError:
        raise TextsUnavailable(REASON_PN, kind="slow") from None
    except core.ConnectionError:
        raise TextsUnavailable(REASON_HELD, kind="held") from None
    except asyncio.CancelledError:
        raise
    except Exception as error:
        if macloop.chain_matches(error, _usb_names()):
            raise
        raise TextsUnavailable(REASON_HELD, kind="held") from None
    finally:
        mux.__dict__.pop("on_mcc_pn", None)
        if mux.state == state.OPENING:
            mux.change_state(state.CONNECTED)
        if mux.open_result is result:
            mux.open_result = None
        mux.open_pn = None
        half = mux.dlcs.get(dlci)
        if half is not None and half.state != rfcomm.DLC.State.CONNECTED:
            mux.dlcs.pop(dlci, None)
            half.abort()


def _usb_names():
    from . import lifecycle           # lazily: lifecycle pulls in more than the unarmed path imports
    return lifecycle.USB_CLASS_NAMES


class Texts:
    """The three text operations and the session behind them. `get_link()` returns the current `Link` or None."""

    def __init__(self, get_link, *, clock=time.monotonic, packet_timeout=5.0, open_budget=25.0, sdp_timeout=8.0,
                 pn_timeout=5.0, close_wait=2.0):
        self._get_link = get_link
        self._clock = clock
        self.packet_timeout, self.open_budget, self.sdp_timeout = packet_timeout, open_budget, sdp_timeout
        self.pn_timeout, self.close_wait = pn_timeout, close_wait
        self.list_budget, self.body_budget = 9.0, 4.5      # inside the submit windows of 10 s and 5 s
        self.guard = TextsGuard(clock)
        self._session = None
        self._opening = None                  # (epoch, task)
        self._record = None                   # (epoch, record)
        self._lock = None
        self._ids = collections.OrderedDict()
        self._state, self._reason = "closed", ""
        self._mux_role = ""
        self._record_view = {}
        self.length_mismatches = 0
        self.last_push = None                 # numbers about the last push (never a body, a number or a handle)

    # ----- state -----

    def usable(self):
        return not self.guard.off

    def _set(self, state, reason=""):
        self._state, self._reason = state, reason

    def status(self):
        sess = self._session
        alive = bool(sess is not None and not sess.pipe.dead and not sess.closing)
        state = self._state if not (self._state == "open" and not alive) else "closed"
        return {"texts_state": "off" if self.guard.off else state,
                "texts_reason": REASON_OFF if self.guard.off else self._reason,
                "texts_trips_hour": self.guard.count(), "texts_mux_role": self._mux_role,
                "texts_record": dict(self._record_view), "texts_length_mismatches": self.length_mismatches,
                "texts_last_push": dict(self.last_push) if self.last_push else None,
                "map_session": alive, "obex": self.usable()}

    def _check_off(self):
        if self.guard.off:
            raise TextsUnavailable(REASON_OFF, kind="off")

    def _count_violation(self, reason):
        off = self.guard.note()
        log.warning("texts: the phone broke the protocol (%s); %d in the last hour%s", reason, self.guard.count(),
                    "; texts are now off until the service restarts" if off else "")
        if off:
            self._set("off", REASON_OFF)

    # ----- the link -----

    def _link(self):
        link = self._get_link()
        if link is None or not link.ready or not link.current():
            raise macloop.BackendNotReady(REASON_NOT_READY)
        return link

    def _lock_obj(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _gate(self, job, link):
        if job.abandoned:
            raise macloop.BackendBusy("the caller gave up; nothing more was sent")
        if not link.current():
            raise obex.ObexClosed()

    # ----- opening -----

    async def _find_record(self, link):
        from bumble import core, sdp
        async with sdp.Client(link.connection) as client:
            found = await client.search_attributes(
                uuids=[core.BT_MESSAGE_ACCESS_SERVER_SERVICE],
                attribute_ids=[sdp.SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID, sdp.SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID,
                               sdp.SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID, 0x0200, 0x0315, 0x0316, 0x0317])
        return mapc.select_record(_plain_records(found))

    async def _record_for(self, link):
        cached = self._record
        if cached is not None and cached[0] == link.epoch:
            return cached[1]
        try:
            record = await asyncio.wait_for(self._find_record(link), self.sdp_timeout)
        except mapc.MapRecordError as error:
            raise TextsUnavailable(str(error)) from None
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if macloop.chain_matches(error, _usb_names()):
                raise
            raise TextsUnavailable(REASON_RECORD) from None
        self._record = (link.epoch, record)
        self._record_view = {"channel": record["channel"], "psm_offered": record["psm_offered"],
                             "version": record["version"], "features": record["features"], "types": record["types"]}
        return record

    async def _open_session(self, link):
        from bumble import rfcomm
        self._check_off()
        record = await self._record_for(link)
        mux = getattr(getattr(link, "dlc", None), "multiplexer", None)
        if mux is None:
            raise TextsUnavailable(REASON_NO_MUX)
        dlc = await open_dlc(mux, record["channel"], timeout=self.pn_timeout)
        pipe = _Pipe(lambda reason: self._on_idle_violation(sess, reason))
        pipe.active = True
        role = "initiator" if mux.role == rfcomm.Multiplexer.Role.INITIATOR else "responder"
        sess = _Session(link.epoch, mux, dlc, pipe, role, self.packet_timeout, self.close_wait)
        original = dlc.on_disc_frame

        def on_disc(frame):                  # Bumble ignores a DISC from the phone beyond answering it: notice it
            try:
                original(frame)
            finally:
                dlc.change_state(rfcomm.DLC.State.DISCONNECTED)
                mux.dlcs.pop(dlc.dlci, None)
                pipe.kill()

        dlc.on_disc_frame = on_disc
        dlc.on(rfcomm.DLC.EVENT_CLOSE, pipe.kill)
        dlc.sink = pipe.feed
        sess.client.gate = lambda: None if link.current() else _raise(obex.ObexClosed())
        self._mux_role = role
        try:
            features = 0 if record["features"] is not None and record["features"] & FEATURES_BIT else None
            await sess.client.connect(mapc.MAS_UUID, features=features)
            for name in ("", "telecom", "msg"):
                await sess.client.set_path(name)
        except asyncio.CancelledError:
            await self._close_session(sess, polite=False)
            raise
        except Exception as error:
            mapped = await self._translate(sess, error)
            if mapped is None:
                await self._close_session(sess, polite=False)
                raise
            raise mapped from None
        finally:
            pipe.active = False
            sess.client.gate = None
        self._session = sess
        self._set("open")
        log.info("texts: the message channel is open (we are the multiplexer's %s)", role)
        return sess

    async def _open_task(self, link):
        try:
            return await asyncio.wait_for(self._open_session(link), self.open_budget)
        except asyncio.TimeoutError:
            self._set("closed", REASON_SLOW)
            raise TextsUnavailable(REASON_SLOW, kind="slow") from None
        except TextsUnavailable as error:
            self._note_failure(error)
            raise

    def _note_failure(self, error):
        if error.kind == "held":
            self._set("held_elsewhere", error.refusal_reason)
        elif error.kind == "refused":
            self._set("refused_by_phone", error.refusal_reason)
        elif error.kind != "off":
            self._set("closed", error.refusal_reason)

    async def _ensure(self, link, window):
        sess = self._session
        if sess is not None:
            if sess.epoch == link.epoch and not sess.pipe.dead and not sess.closing:
                return sess
            await self._close_session(sess, polite=False)
        opening = self._opening
        if opening is None or opening[0] != link.epoch or opening[1].done():
            spawn = getattr(link, "spawn", asyncio.ensure_future)
            opening = self._opening = (link.epoch, spawn(self._open_task(link)))
        task = opening[1]
        done, _ = await asyncio.wait({task}, timeout=max(window, 0.05))
        if not done:
            raise TextsUnavailable(REASON_SLOW, kind="slow")        # the open goes on; the next job joins it
        if task.cancelled():
            raise TextsUnavailable(REASON_NOT_READY)
        error = task.exception()
        if error is not None:
            raise error
        return task.result()

    # ----- closing and errors -----

    async def _close_session(self, sess, *, polite=True, abort=False):
        from bumble import rfcomm
        if sess.closing:
            return
        sess.closing = True
        if self._session is sess:
            self._session = None
        client, pipe = sess.client, sess.pipe
        pipe.active, client.gate = True, None
        try:
            if abort and client.in_flight and not pipe.dead:
                await asyncio.wait_for(client.abort(), self.close_wait + 0.5)
            if polite and not client.in_flight and not pipe.dead and client.connection_id is not None:
                await asyncio.wait_for(client.disconnect(), self.close_wait + 0.5)
        except Exception:
            pass
        pipe.kill()
        dlc = sess.dlc
        try:
            if dlc.state == rfcomm.DLC.State.CONNECTED:
                await asyncio.wait_for(dlc.disconnect(), self.close_wait)
        except Exception:
            pass
        sess.mux.dlcs.pop(dlc.dlci, None)
        if dlc.state not in (rfcomm.DLC.State.DISCONNECTED, rfcomm.DLC.State.RESET):
            dlc.abort()
        if self._state == "open":
            self._set("closed")

    def _on_idle_violation(self, sess, reason):
        if sess.closing or self._session is not sess:
            return
        self._count_violation(reason)
        asyncio.ensure_future(self._close_session(sess, polite=False))

    async def close(self):
        """map_reset: end the session politely and forget the record, so the next operation starts fresh."""
        self._record = None
        sess = self._session
        if sess is not None:
            await self._close_session(sess)

    async def _translate(self, sess, error):
        """Close, count and map what went wrong. Returns the exception to raise instead, or None to re-raise as is."""
        if isinstance(error, obex.ObexViolation):
            self._count_violation(error.reason)
            await self._close_session(sess, polite=False)
            return TextsUnavailable(REASON_OFF if self.guard.off else REASON_VIOLATION, kind="off" if self.guard.off else "")
        if isinstance(error, (obex.ObexTimeout, asyncio.TimeoutError)):
            await self._close_session(sess, abort=True)
            return TextsUnavailable(REASON_TIMEOUT, kind="slow")
        if isinstance(error, obex.ObexClosed):
            await self._close_session(sess, polite=False)
            return TextsUnavailable(REASON_CLOSED)
        if isinstance(error, obex.ObexRefused):
            if error.code == 0xC3:
                self._set("refused_by_phone", REASON_FORBIDDEN)
                await self._close_session(sess)
                return TextsUnavailable(REASON_FORBIDDEN, kind="refused")
            if error.code == 0xC4:
                return TextsUnavailable(REASON_GONE, kind="gone")
            return TextsUnavailable(f"the phone refused the request (OBEX code 0x{error.code:02x})")
        if isinstance(error, (macloop.BackendBusy, macloop.BackendNotReady, mapc.TextsBodyError, TextsUnavailable)):
            if sess.client.in_flight:
                await self._close_session(sess, abort=True)
            return None
        if macloop.chain_matches(error, _usb_names()):
            return None
        log.error("texts: an operation failed (%s)", type(error).__name__)
        await self._close_session(sess, polite=False)
        return TextsUnavailable(f"texts failed ({type(error).__name__})")

    # ----- one operation -----

    @contextlib.asynccontextmanager
    async def _session_for(self, job, budget):
        loop = asyncio.get_running_loop()
        end = loop.time() + budget
        self._check_off()
        self._link()
        lock = self._lock_obj()
        await lock.acquire()
        sess = None
        try:
            if job.abandoned:
                raise macloop.BackendBusy("the caller gave up; nothing was sent")
            self._check_off()
            link = self._link()
            sess = await self._ensure(link, end - loop.time())
            sess.pipe.active = True
            sess.client.gate = lambda: self._gate(job, link)
            yield sess, end
        finally:
            if sess is not None:
                sess.pipe.active = False
                sess.client.gate = None
                sess.client.before_first_put_byte = None
            lock.release()

    @staticmethod
    async def _within(end, awaitable):
        return await asyncio.wait_for(awaitable, max(end - asyncio.get_running_loop().time(), 0.05))

    def _remember(self, entries):
        for m in entries:
            self._ids[m["id"]] = None
            self._ids.move_to_end(m["id"])
        while len(self._ids) > KNOWN_IDS:
            self._ids.popitem(last=False)

    async def list(self, job, folder, count):
        if folder not in FOLDERS:
            raise TextsUnavailable("that folder is not available")
        count = max(1, min(int(count), 1000))
        async with self._session_for(job, self.list_budget) as (sess, end):
            try:
                got = await self._within(end, sess.client.get(mapc.LISTING_TYPE, folder, mapc.listing_params(count),
                                                              mapc.MAX_LISTING_BYTES))
                mapc.check_response_params(got.app_params)
                entries = mapc.parse_listing(got.body, count)
            except Exception as error:
                mapped = await self._translate(sess, error)
                if mapped is None:
                    raise
                raise mapped from None
        self._remember(entries)
        return entries

    async def get_body(self, job, mid):
        name = mapc.handle_name(mid)
        if name is None or mid not in self._ids:
            raise KeyError("unknown message id; list first")
        async with self._session_for(job, self.body_budget) as (sess, end):
            try:
                got = await self._within(end, sess.client.get(mapc.MESSAGE_TYPE, name, mapc.message_params(),
                                                              mapc.MAX_MESSAGE_BYTES))
                mapc.check_response_params(got.app_params)
                text, info = mapc.parse_bmessage_ex(got.body)
            except Exception as error:
                mapped = await self._translate(sess, error)
                if mapped is None:
                    raise
                raise mapped from None
        if info.length_mismatch:
            self.length_mismatches += 1
        return text

    async def push(self, job, bmsg, timeout):
        """Returns "complete", "error" or "timeout" once the first Put byte has left (`job.mark_sent` runs right
        before it). Everything before that raises with `before_push` set; link loss after it is a TimeoutError.

        What decides the outcome (the Message Access Profile's PushMessage): a final SUCCESS answer to a well-formed
        exchange is "complete" whether or not the phone returned a handle (Name header); "timeout" is silence after the
        body was fully sent; "error" is a refusal or a protocol violation after the first byte; loss of the link is a
        TimeoutError. Each push leaves its numbers in `last_push` (status: texts_last_push), never any content."""
        started = self._clock()
        outcome = "raised"
        box = []                              # the OBEX client of this push, kept for its numbers after the session closes
        try:
            result = await self._push(job, bmsg, timeout, box)
            outcome = result
            return result
        except TextsUnavailable as error:
            outcome = "before_push" if getattr(error, "before_push", False) else "error"
            raise
        except TimeoutError:
            outcome = "link_lost"
            raise
        finally:
            facts = (box[0].put_facts if box and job.state == macloop.SENT else None) or {}
            code = facts.get("final_code")
            self.last_push = {
                "outcome": outcome,
                "code_class": None if code is None else "success" if code == obex.CODE_SUCCESS
                else "refusal" if code >= 0xC0 else "other",
                "handle_returned": bool(facts.get("handle_returned")),
                "bytes_sent": int(facts.get("bytes", 0)),
                "packets": int(facts.get("packets", 0)),
                "continues_after_final": int(facts.get("continues_after_final", 0)),
                "duration_s": round(self._clock() - started, 2)}

    async def _push(self, job, bmsg, timeout, box):
        data = bmsg.encode("utf-8") if isinstance(bmsg, str) else bytes(bmsg)
        if len(data) > MAX_PUSH_BYTES:
            raise TextsUnavailable(REASON_TOO_BIG)
        async with self._session_for(job, max(1.0, timeout - 2.0)) as (sess, end):
            box.append(sess.client)
            sess.client.before_first_put_byte = job.mark_sent
            try:
                await self._within(end, sess.client.put(mapc.MESSAGE_TYPE, "outbox", mapc.push_params(), data))
                return "complete"
            except Exception as error:
                sent = job.state == macloop.SENT
                mapped = await self._translate(sess, error)
                if not sent:
                    if mapped is None:
                        raise
                    raise mapped from None
                if isinstance(error, (obex.ObexClosed, macloop.BackendBusy)):
                    raise TimeoutError("the link ended while the text was in flight; it may have been sent") from None
                if isinstance(error, (obex.ObexTimeout, asyncio.TimeoutError)):
                    return "timeout"
                if mapped is None:
                    raise
                return "error"


def _raise(error):
    raise error


# ----- the record, from Bumble's data elements to plain values -----

def _plain_records(found):
    """[{channel, psm, instance, types, version, features}] from an SDP search result. Anything odd in one record
    leaves that field None (select_record then refuses the record); nothing here raises."""
    from bumble import core, sdp
    out = []
    for attributes in list(found)[:8]:
        rec = {"channel": None, "psm": None, "instance": None, "types": None, "version": None, "features": None}
        for attribute in list(attributes)[:16]:
            try:
                value = attribute.value
                if attribute.id == sdp.SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID:
                    for proto in list(value.value)[:8]:
                        items = list(proto.value)
                        if (len(items) > 1 and items[0].type == sdp.DataElement.UUID
                                and items[0].value == core.BT_RFCOMM_PROTOCOL_ID
                                and items[1].type == sdp.DataElement.UNSIGNED_INTEGER):
                            rec["channel"] = int(items[1].value)
                elif attribute.id == sdp.SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID:
                    for proto in list(value.value)[:8]:
                        items = list(proto.value)
                        if len(items) > 1 and items[0].value == core.BT_MESSAGE_ACCESS_PROFILE_SERVICE:
                            rec["version"] = int(items[1].value)
                elif value.type == sdp.DataElement.UNSIGNED_INTEGER:
                    key = {0x0200: "psm", 0x0315: "instance", 0x0316: "types", 0x0317: "features"}.get(attribute.id)
                    if key:
                        rec[key] = int(value.value)
            except Exception:
                continue
        if rec["types"] is None:
            rec["types"] = 0
        out.append(rec)
    return out
