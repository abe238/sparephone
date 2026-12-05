"""Incoming calls answered by the voice agent with an inbound brief (the internal project notes (not published), step 2, smallest form).

Off unless voice.toml names a brief file in `inbound_brief`. Then, while the service's `auto_answer` is exactly false
(the service would otherwise greet the caller and hang up), the voice loop asks the service to `answer` a ringing call
and holds a conversation with that brief: the same CallSession, brief checks and guards as `sparephone talk`, and a
result file in the same folder and schema. Nothing here widens who is answered: the service's `answer` op still
applies inbound_answer, the allowlist, the emergency window and call waiting. On top of that the agent answers only
the owner (caller ID match) unless `inbound_callers = "allowlist"`, and at most ANSWERS_PER_HOUR calls an hour.

Client side only, through the documented service API (status, wait_for_event, answer, hangup, the audio sockets): the
same on the Linux and the Mac route. What it leaves out for now: the design's registration handover with auto_answer
on (no greeting fallback when the agent is not running: the call just rings), recording (record = true is refused),
and an inbound-worded system prompt (the brief's caller and ask carry the inbound role).
"""
import datetime
import logging
import time

from . import config as cfgmod, talk
from .line import LineError, active_call
from .session import CallSession, State

log = logging.getLogger("sparephone.voice")

ANSWERS_PER_HOUR = 4        # the design's agent_answers_per_hour default. Ceiling: in memory, so a restarted agent
                            # starts counting again; move it to the service's on-disk limits if that matters.
ANSWER_TIMEOUT_S = 40.0     # the service's answer op waits for the call to go active before it replies
CALLERS = ("owner", "allowlist")
# answer replies that mean the call is not ours: refused by policy, gone, the line busy, or answered already by another
# client (duplicate). Any other reply (unknown, error, none) is checked against status and our call is hung up.
NO_CALL_OF_OURS = ("blocked_by_policy", "no_call", "busy", "unavailable", "duplicate", "invalid_argument")


def load_inbound_brief(path, opener=talk.DEFAULT_OPENER):
    """talk.load_brief (mode 0600, the AI-opening and wording checks), plus: no recording on an incoming call yet.
    `opener`: the service config's (config.service_opener())."""
    brief = talk.load_brief(path, opener)
    if brief.record:
        raise talk.TalkError("inbound brief: record = true is not supported for incoming calls yet", talk.EXIT_USAGE)
    return brief


class Inbound:
    """One voice agent's inbound answering. Everything injected (as talk.Talk) so tests run whole calls on fakes."""

    def __init__(self, brief, vcfg, engines, store, *, request, line_factory, clock, wall, sleep, out, err,
                 callers="owner", service_opener=None):
        if callers not in CALLERS:
            raise ValueError("inbound_callers: one of owner, allowlist")
        self.brief, self.vcfg, self.engines, self.store = brief, talk.call_cfg(vcfg, brief), engines, store
        self.request, self.line_factory, self.clock, self.wall, self.sleep = request, line_factory, clock, wall, sleep
        self.out, self.err, self.callers = out, err, callers
        # () -> the service config's opener, read again at each answered call (config.service_opener); None: the
        # opener vcfg carries (config.with_service_opener) is kept
        self.service_opener = service_opener
        self.since = None                  # the event cursor; None until the first status read
        self.answered_at = []              # clock times of calls this agent answered (the hourly cap)

    def ready(self, reply):
        """May this agent answer an incoming call now, given a status reply? Only with auto_answer exactly false (on,
        the service greets and hangs up, and a second answer would end the call) and no call owned."""
        return bool(reply) and reply.get("auto_answer") is False and not reply.get("call")

    def step(self, reply, timeout=1.0):
        """Wait up to `timeout` for a ringing call and serve it. Returns the result path of a served call, else None."""
        if not self.ready(reply):
            self.since = None              # resume from "now" when answering becomes possible again
            self.sleep(timeout)
            return None
        if self.since is None:
            self.since = reply.get("event_seq")
        ev, code = talk._ask(self.request, "wait_for_event", {"types": ["call.incoming"], "since": self.since,
                                                               "timeout": timeout}, False, timeout=timeout + 10)
        if code is not None or ev.get("status") != "ok":
            self.sleep(timeout)
            return None
        self.since = ev.get("event_seq", self.since)
        got = ev.get("event") or {}
        if ev.get("cursor_expired") or got.get("type") != "call.incoming":
            return None
        cid = got.get("call_id")
        if not talk.safe_id(cid):
            return None
        if self.callers == "owner" and got.get("caller_is_owner") is not True:
            log.info("inbound %s: not the owner; left to the service's own rules", cid)
            return None
        if self.callers == "allowlist" and got.get("caller_known") is not True:
            return None
        now = self.clock.now()
        self.answered_at = [t for t in self.answered_at if now - t < 3600]
        if len(self.answered_at) >= ANSWERS_PER_HOUR:
            self.err(f"inbound {cid}: not answered: {ANSWERS_PER_HOUR} calls answered in the last hour")
            return None
        try:
            return self.answer(cid, caller_is_owner=got.get("caller_is_owner") is True)
        finally:
            self.since = None              # resume from "now": a call that rang during this one is not answered late

    def answer(self, cid, caller_is_owner=False):
        """Ask the service to answer `cid` (its policy decides), then talk. The call is never left up: every path
        that may hold it ends with a hang-up of this call id."""
        t0, started = self.clock.now(), self.wall()
        res, code = talk._ask(self.request, "answer", {"call_id": cid}, True, timeout=ANSWER_TIMEOUT_S)
        if code is None and res.get("status") == "ok":
            self.answered_at.append(t0)
            try:
                return self._talk(cid, caller_is_owner, started, t0)
            finally:
                self._hangup(cid)
        status = res.get("status")
        log.info("inbound %s: not answered: %s %s", cid, talk._word(status), talk._word(res.get("rule")))
        if code is None and status in NO_CALL_OF_OURS:
            return None                    # the service said no, or someone else answered it: never hung up here
        # unknown, error or no reply: the call may be live and ours (with or without audio): end it if it is
        st, down = talk._ask(self.request, "status", {}, False, timeout=15)
        if down is None and ((st.get("call") or {}).get("call_id") == cid):
            self._hangup(cid)
        return None

    def _hangup(self, cid):
        res, code = talk._ask(self.request, "hangup", {"call_id": cid}, True, timeout=15)
        if code is not None or res.get("status") not in ("ok", "no_call"):
            self.err(f"inbound {cid}: the hang-up was not confirmed: hang up on the phone itself")

    def _audio_up(self, cid):
        deadline = self.clock.now() + talk.AUDIO_WAIT_S
        while True:
            try:
                call = active_call(self.request)
            except Exception:
                return False
            if call and call.get("call_id") == cid:
                return True
            if self.clock.now() >= deadline:
                return False
            self.sleep(0.5)

    def _talk(self, cid, caller_is_owner, started, t0):
        stt, brain, tts, vad, native = self.engines
        session = line = None
        if not self._audio_up(cid):
            return self._result(cid, caller_is_owner, started, t0, None, code_status="no_audio")
        try:
            line = self.line_factory(cid)
        except LineError:
            return self._result(cid, caller_is_owner, started, t0, None, code_status="no_audio")
        if self.service_opener is not None:
            self.vcfg = cfgmod.with_service_opener(self.vcfg, self.service_opener())
        try:
            # listen_first off: we answered, so the opening (it says it is an AI) is the first thing the caller hears.
            # caller_called: a person rang us; the outbound voicemail and long-turn screens would hang up on a message.
            session = CallSession(line=line, stt=stt, brain=brain, tts=tts, vad=vad, cfg=self.vcfg, clock=self.clock,
                                  native_end_call=native, brief=self.brief.call, listen_first=False, caller_called=True)
            session.start()
            limit = self.clock.now() + self.brief.call.max_call_s + talk.LOOP_SLACK_S
            while session.state is not State.ENDED:
                line.wait(0.02)
                session.step()
                if self.clock.now() > limit:
                    session._finish(session.end_reason or "max_call", hangup=True)
        finally:
            if session is None or session.state is not State.ENDED:
                try:
                    line.hangup()
                except Exception:
                    pass
            try:
                line.close()
            except Exception:
                pass
            if session is not None:
                try:
                    session._warm_ear(False)
                except Exception:
                    pass
            talk._close_brain(brain)
        try:
            trusted, untrusted = talk.decide_outcome(session, self.brief, brain, self.clock, self.sleep)
        finally:
            talk._close_brain(brain)
        return self._result(cid, caller_is_owner, started, t0, session, trusted_outcome=trusted,
                            untrusted_outcome=untrusted)

    def _result(self, cid, caller_is_owner, started, t0, s, *, code_status=None, trusted_outcome=None,
                untrusted_outcome=None):
        """The talk result schema, for an incoming call: no number, no number hash; the caller's own words are not
        kept (nothing is recorded), only the model's reading of them under "untrusted"."""
        outcome = trusted_outcome or {"status": code_status, "decided_by": "code", "extraction_failed": False}
        model = untrusted_outcome or {"status": None, "summary": "", "collected": {}}
        trusted = {
            "call_id": cid, "direction": "incoming", "to_label": "inbound", "number_hash": None,
            "caller_is_owner": bool(caller_is_owner),      # caller ID: a hint, never authentication
            "started": datetime.datetime.fromtimestamp(started).astimezone().isoformat(timespec="seconds"),
            "duration_s": round(self.clock.now() - t0),
            "end_reason": s.end_reason if s else code_status,
            "far_end_kind": s.far_end_kind if s else "unknown",
            "opening_completed": bool(s and talk._opening_spoken(s)),
            "callback_said": bool(s and s.callback_said),
            "recorded": False, "callee_words_kept": False,
            "status": outcome["status"], "decided_by": outcome["decided_by"],
            "extraction_failed": outcome["extraction_failed"],
            "turns": len(s.turns) if s else 0, "stats": s.stats() if s else {}}
        greeting, rest = talk.split_greeting(s.transcript_log if s else [])
        untrusted = {"note": talk.UNTRUSTED_NOTE, "status": model["status"], "summary": model["summary"],
                     "collected": model["collected"], "transcript": talk.stored_transcript(rest, self.brief, False)}
        # in-N ids start again at every service start: the time keeps each result's name apart
        name = f"inbound-{time.strftime('%Y%m%d-%H%M%S', time.localtime(started))}-{cid}"
        path = self.store.result_path(name)
        self.store.write_result(path, {"schema": talk.RESULT_SCHEMA, "trusted": trusted, "untrusted": untrusted})
        self.out(talk.summary_line(cid, path))
        return path
