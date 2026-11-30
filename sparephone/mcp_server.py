"""MCP stdio server: a thin front for sparephoned's control socket, meant to be
launched over SSH, e.g.  ssh user@host sparephone/bin/sparephone mcp

Newline-delimited JSON-RPC 2.0 on stdin/stdout; nothing else is ever written to
stdout (logs go to stderr). A tools/call is never replayed: if the service
drops mid-request the result says it may have acted (technique: pinky's MCP
shim, Apache-2.0; rewritten). There is no approve tool.
"""
import json
import sys

from . import __version__, client

SERVER_INFO = {"name": "sparephone", "version": __version__}
DEFAULT_PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")

_STR = {"type": "string"}
TOOLS = [
    {"name": "phone_status", "op": "status",
     "description": "Phone link, current call, policy and remaining hourly limits. Call this first. "
                    "call.caller_is_owner: an answered incoming call from the configured owner's "
                    "caller ID (a hint, not authentication). other_calls[].answer_timed_out: a "
                    "ringing call whose Answer timed out (or was not active in time) and was released; "
                    "it is not answered again.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "phone_dial", "op": "dial", "mutates": True,
     "description": "Dial an allowlisted number. to='owner' dials the owner without revealing the "
                    "number. call_id is required and makes retries safe: a repeated call_id never "
                    "dials again. Returns once the call is dialing; use phone_wait_for_event for "
                    "call.active / call.ended.",
     "inputSchema": {"type": "object", "required": ["call_id"],
                     "properties": {"to": dict(_STR, default="owner"), "call_id": _STR}}},
    {"name": "phone_answer", "op": "answer", "mutates": True,
     "description": "Answer the ringing call, if the owner's mode allows it (off, allowlist or any); "
                    "otherwise blocked_by_policy with the rule. Call waiting is never answered. "
                    "A call already answered by the service returns duplicate (already_answered), "
                    "nothing sent. If Answer times out, the result is unknown with released true and "
                    "rule answer_timed_out: the service gave the call up (it may ring on for the "
                    "handset or connect with no audio of ours) and will not hang it up; answering it "
                    "again is blocked_by_policy, rule answer_timed_out. The same happens, with rule "
                    "answer_not_active, if the phone accepts Answer but the call is not active "
                    "within 3 s; calls_unreadable true there means the call list could not be "
                    "read, the state is the last one seen and the call may be live.",
     "inputSchema": {"type": "object", "properties": {"call_id": _STR}}},
    {"name": "phone_hangup", "op": "hangup", "mutates": True,
     "description": "Hang up the call the service owns and confirm it ended.",
     "inputSchema": {"type": "object", "properties": {"call_id": _STR}}},
    {"name": "phone_send_dtmf", "op": "send_dtmf", "mutates": True,
     "description": "Send keypad tones (0-9 * # A-D, max 32) on the active owned call, one per second, "
                    "starting 3 s after the call went active. Refused (blocked_by_policy, rule "
                    "not_the_only_active_call) whenever any other call is on the phone or the owned call "
                    "is not the active one; digits_sent says how many went out.",
     "inputSchema": {"type": "object", "required": ["digits"],
                     "properties": {"digits": _STR, "call_id": _STR}}},
    {"name": "phone_send_sms", "op": "send_sms", "mutates": True,
     "description": "Send a text to an allowlisted number (to='owner' by default). request_id is "
                    "required; a repeat never sends twice. Result: sent (accepted by the phone), "
                    "not_sent (safe to retry with a new request_id) or unknown (do NOT retry).",
     "inputSchema": {"type": "object", "required": ["text", "request_id"],
                     "properties": {"to": dict(_STR, default="owner"), "text": _STR, "request_id": _STR}}},
    {"name": "phone_read_sms", "op": "read_sms",
     "description": "List recent texts as metadata only: id, time, whether the sender is known, "
                    "length. include_body returns message text only if the owner allowed it in the "
                    "service config; otherwise blocked_by_policy.",
     "inputSchema": {"type": "object", "properties": {
         "folder": dict(_STR, enum=["inbox", "sent", "outbox", "deleted"], default="inbox"),
         "count": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
         "include_body": {"type": "boolean", "default": False}}}},
    {"name": "phone_wait_for_event", "op": "wait_for_event",
     "description": "Wait (max 50 s) for the next event: call.incoming, call.dialing, call.alerting, "
                    "call.active, call.ended, call.greeted, audio.ready, sms.received. Pass since=<event seq> to "
                    "not miss events between calls. call.incoming may repeat for the same call_id with "
                    "updated caller fields (caller_hidden true, then false), only while the call still "
                    "rings, unanswered and undeclined. call.incoming carries caller_known, caller_hidden "
                    "and caller_is_owner (the configured owner exactly; from caller ID, which can be "
                    "spoofed, so a hint, not authentication); never the number.",
     "inputSchema": {"type": "object", "properties": {
         "types": {"type": "array", "items": _STR},
         "timeout": {"type": "number", "maximum": 50, "default": 30},
         "since": {"type": "integer"}}}},
]
BY_NAME = {t["name"]: t for t in TOOLS}
ERROR_STATUSES = {"error", "unavailable", "invalid_argument"}


def _tool_result(res):
    status_ = res.get("status", "error")
    text = f"status: {status_}\n" + json.dumps(res, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": status_ in ERROR_STATUSES}


def call_tool(name, args, request=client.request):
    tool = BY_NAME.get(name) if isinstance(name, str) else None
    if not tool:
        return None
    try:
        res = request(tool["op"], args or {})
    except client.ServiceDown as e:
        if tool.get("mutates") and ("before a reply" in str(e) or "timeout" in str(e)):
            res = {"status": "unknown", "detail": "the service dropped mid-request; it may have acted. "
                                                  "Check phone_status before retrying."}
        else:
            res = {"status": "unavailable", "detail": str(e)}
    return _tool_result(res)


def handle(msg, request=client.request):
    """Return the response object for one JSON-RPC message, or None."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:                      # notification (e.g. notifications/initialized)
        return None
    params = msg.get("params")
    if params is not None and not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}
    msg = dict(msg, params=params or {})
    if method == "initialize":
        asked = msg["params"].get("protocolVersion")
        proto = asked if asked in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        result = {"protocolVersion": proto, "serverInfo": SERVER_INFO,
                  "capabilities": {"tools": {"listChanged": False}}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{k: t[k] for k in ("name", "description", "inputSchema")} for t in TOOLS]}
    elif method == "tools/call":
        params = msg["params"]
        args = params.get("arguments")
        if args is not None and not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "arguments must be an object"}}
        result = call_tool(params.get("name"), args, request)
        if result is None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(code, message, mid=None):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _id_ok(v):
    """A JSON-RPC id: a string, a finite number or null. True/false are not
    numbers here (bool is an int in Python), and NaN or Infinity cannot be
    written back as JSON."""
    if v is None or isinstance(v, str):
        return True
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    return v == v and v not in (float("inf"), float("-inf"))


def main():
    out = sys.stdout
    # Bytes where stdin has them, so a line that is not UTF-8 is refused whole here and the loop goes on
    # (the text reader would raise out of the loop).
    for line in getattr(sys.stdin, "buffer", sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8") if isinstance(line, bytes) else line)
        except (ValueError, RecursionError):     # bad JSON, bad UTF-8, or nested too deep to read
            resp = _error(-32700, "parse error")
        else:
            try:
                if not isinstance(msg, dict):
                    resp = None
                elif not _id_ok(msg.get("id")):
                    # An id is a string, a number or null. Anything else is not handled, and not echoed.
                    resp = _error(-32600, "invalid request: id must be a string or a number")
                else:
                    resp = handle(msg)
            except Exception as e:
                # Answer and keep serving. Never the exception text: it can quote the request.
                print(f"sparephone-mcp: request failed: {type(e).__name__}", file=sys.stderr)
                resp = None if msg.get("id") is None else _error(-32603, "internal error", msg["id"])
        if resp is not None:
            try:
                text = json.dumps(resp)
            except Exception as e:               # a reply that cannot be written; its id may be the cause
                print(f"sparephone-mcp: reply not written: {type(e).__name__}", file=sys.stderr)
                text = json.dumps(_error(-32603, "internal error"))
            out.write(text + "\n")
            out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
