"""Classify deferred reads from the observed response, without starting any request."""

_TRANSIENT_STATUS = frozenset({500, 502, 503, 504, 522, 523, 524})


def transient_read(failure: dict) -> bool:
    """A later, explicitly requested batch may revisit these cases once."""
    reason = failure.get("reason")
    stage = failure.get("stage")
    if stage == "dns" and reason == "address_rejected":
        return failure.get("dns_error") in ("temporary_failure", "timeout")
    if stage == "site_rules" and reason == "robots_unavailable":
        rules = failure.get("rules", {})
        return (rules.get("state") == "network_error" and rules.get("status_code") is None) or (
            rules.get("state") == "server_error" and rules.get("status_code") in _TRANSIENT_STATUS
        )
    trace = failure.get("document_trace", [])
    if not trace:
        return False
    last = trace[-1]
    if reason == "network_error" and stage == "before_headers":
        return (
            last.get("state") == "network_error"
            and last.get("status_code") is None
            and last.get("error")
            in (
                "NetworkError",
                "ConnectError",
                "ReadError",
                "ConnectTimeout",
                "ReadTimeout",
                "TimeoutError",
                "DocumentResponseTimeoutError",
                "RemoteProtocolError",
            )
        )
    return reason == "server_error" and stage == "document" and last.get("status_code") in _TRANSIENT_STATUS
