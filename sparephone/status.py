"""The fixed set of result statuses. Every operation returns exactly one.
Agents branch on these instead of parsing prose (technique from pinky's MCP
result statuses).

Every result is a JSON object with "status", and on a result that is not ok a "retry" word:

    never     do not retry
    new_id    safe to retry with a NEW idempotency key
    same_id   safe to repeat with the SAME key
    inspect   the action may have happened: check status or the far side first
    wait      retry later ("retry_after_s" when known)

result() fills a default retry word for each status; a call site that knows better passes retry=.
"""

OK = "ok"                              # done; see the result fields (a sent text is ok with sent: true)
NOT_SENT = "not_sent"                  # SMS definitely not sent; safe to retry with a new id
UNKNOWN = "unknown"                    # outcome unknown; do NOT retry automatically
BLOCKED_BY_POLICY = "blocked_by_policy"  # refused by a rule; see "rule"
RATE_LIMITED = "rate_limited"
INVALID_ARGUMENT = "invalid_argument"
BUSY = "busy"                          # another call exists, or one op at a time
NO_CALL = "no_call"                    # no call (of ours) to act on
TIMEOUT = "timeout"                    # an op ran out of time and its outcome is unknown (an empty wait is ok)
UNAVAILABLE = "unavailable"            # phone, PipeWire or obexd not reachable
DUPLICATE = "duplicate"                # call_id/request_id seen; stored result attached
ERROR = "error"                        # unexpected failure; see "detail"

ALL = frozenset({OK, NOT_SENT, UNKNOWN, BLOCKED_BY_POLICY, RATE_LIMITED,
                 INVALID_ARGUMENT, BUSY, NO_CALL, TIMEOUT, UNAVAILABLE,
                 DUPLICATE, ERROR})

RETRY_WORDS = ("never", "new_id", "same_id", "inspect", "wait")

# The retry word a status gets when the call site does not say. Conservative: an outcome that may have
# happened is "inspect". unavailable is "wait" here; a keyed op that refused before using its key says same_id.
DEFAULT_RETRY = {NOT_SENT: "new_id", UNKNOWN: "inspect", BLOCKED_BY_POLICY: "never", RATE_LIMITED: "wait",
                 INVALID_ARGUMENT: "never", BUSY: "wait", NO_CALL: "never", TIMEOUT: "inspect",
                 UNAVAILABLE: "wait", DUPLICATE: "inspect", ERROR: "inspect"}


def result(status, **fields):
    assert status in ALL, status
    out = {"status": status}
    out.update(fields)
    if status != OK and "retry" not in out:
        out["retry"] = DEFAULT_RETRY[status]
    assert out.get("retry", "never") in RETRY_WORDS, out.get("retry")
    return out
