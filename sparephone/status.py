"""The fixed set of result statuses. Every operation returns exactly one.
Agents branch on these instead of parsing prose (technique from pinky's MCP
result statuses)."""

OK = "ok"                              # done; see the result fields
SENT = "sent"                          # SMS accepted by the phone (not proof of delivery)
NOT_SENT = "not_sent"                  # SMS definitely not sent; safe to retry
UNKNOWN = "unknown"                    # outcome unknown; do NOT retry automatically
BLOCKED_BY_POLICY = "blocked_by_policy"  # refused by a rule; see "rule"
RATE_LIMITED = "rate_limited"
INVALID_ARGUMENT = "invalid_argument"
BUSY = "busy"                          # another call exists, or one op at a time
NO_CALL = "no_call"                    # no call (of ours) to act on
TIMEOUT = "timeout"                    # the op's time budget ran out
UNAVAILABLE = "unavailable"            # phone, PipeWire or obexd not reachable
DUPLICATE = "duplicate"                # call_id/request_id seen; stored result attached
ERROR = "error"                        # unexpected failure; see "detail"

ALL = frozenset({OK, SENT, NOT_SENT, UNKNOWN, BLOCKED_BY_POLICY, RATE_LIMITED,
                 INVALID_ARGUMENT, BUSY, NO_CALL, TIMEOUT, UNAVAILABLE,
                 DUPLICATE, ERROR})


def result(status, **fields):
    assert status in ALL, status
    out = {"status": status}
    out.update(fields)
    return out
