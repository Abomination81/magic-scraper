"""Operator guidance from a failed acquisition receipt. No requests or access decisions."""

from .acquisition_review import transient_read

_VERIFICATION_STOPS = frozenset(
    {"rules_challenge", "rendered_challenge", "document_challenge", "access_interstitial"}
)
_DENIAL_STAGES = {
    "rules_forbidden": "site_rules",
    "document_forbidden": "document",
    "denial_page": "document",
}
_RULES_TIMEOUT_ACTIONS = {
    "RulesTcpTimeoutError": "check_rules_tcp_connectivity",
    "RulesTlsTimeoutError": "check_rules_tls_handshake",
    "RulesSendTimeoutError": "check_rules_request_delivery",
    "RulesAwaitHeadersTimeoutError": "check_rules_response_latency",
}


def denial_stage(diagnosis: dict) -> str | None:
    """Group confirmed denials separately from challenges and pre-request holds."""
    return _DENIAL_STAGES.get(diagnosis["problem"])


def _rules(reason: str | None, rules: dict) -> tuple[str, str, str]:
    # A later hop can fail its rules check after an earlier document was received.
    state = rules.get("state")
    status = rules.get("status_code")
    if reason == "robots_disallow":
        return "robots_disallow", "policy", "use_permitted_source"
    if status is None and state in ("challenge", "authentication_required", "forbidden"):
        return "rules_access_hold", "policy", "review_existing_access_hold"
    if reason == "challenge" or state == "challenge":
        return "rules_challenge", "external", "request_authorized_rules_verification"
    if reason == "rate_limited" or state == "rate_limited" or status == 429:
        return "rules_rate_limited", "external", "wait_for_cooldown"
    if status == 511:
        return "rules_network_auth", "external", "check_network_authentication"
    if state == "authentication_required" or status == 401:
        return "rules_auth_required", "external", "confirm_authorized_rules_access"
    if state == "forbidden" or status == 403:
        return "rules_forbidden", "external", "ask_publisher_about_rules_access"
    if rules.get("body_incomplete") or state == "truncated":
        return "rules_incomplete", "unresolved", "check_complete_rules_delivery"
    if state == "network_error" and status is None:
        error = rules.get("error")
        if isinstance(error, str) and error in _RULES_TIMEOUT_ACTIONS:
            return "rules_no_headers", "unresolved", _RULES_TIMEOUT_ACTIONS[error]
        return "rules_no_headers", "unresolved", "check_rules_connectivity"
    if state == "server_error" and isinstance(status, int) and 500 <= status < 600:
        return "rules_server_error", "external", "check_rules_service_status"
    return "rules_unavailable", "unresolved", "review_rules_response"


def _before_headers(last: dict) -> tuple[str, str, str]:
    browser = last.get("browser_reason")
    error = last.get("error") or last.get("timeout_type")
    if browser == "net::ERR_HTTP2_PROTOCOL_ERROR":
        return "http2_protocol_error", "unresolved", "inspect_http2_connection"
    if browser in ("NameNotResolved", "net::ERR_NAME_NOT_RESOLVED"):
        return "dns_resolution_failed", "unresolved", "check_hostname_and_resolver"
    if browser in (
        "net::ERR_CERT_AUTHORITY_INVALID",
        "net::ERR_CERT_COMMON_NAME_INVALID",
        "net::ERR_CERT_DATE_INVALID",
        "net::ERR_SSL_PROTOCOL_ERROR",
    ):
        return "tls_error", "unresolved", "check_certificate_and_tls"
    if error == "PoolTimeout":
        return "connection_pool_timeout", "unresolved", "review_connection_pool"
    if error == "WriteTimeout":
        return "send_timeout", "unresolved", "inspect_connection_trace"
    if error == "ChromiumBlockedError":
        return "browser_blocked", "unresolved", "review_browser_diagnostics"
    if error in ("DocumentResponseTimeoutError", "DocumentTimeoutError", "ReadTimeout", "TimeoutError"):
        return "headers_timeout", "unresolved", "check_response_latency"
    if error in ("ConnectTimeout", "ConnectError"):
        return "connection_failed", "unresolved", "check_connectivity"
    return "no_headers", "unresolved", "inspect_connection_trace"


def _classify(failure: dict, last: dict) -> tuple[str, str, str]:
    stage = failure.get("stage")
    reason = failure.get("reason")
    status = last.get("status_code")
    if stage == "site_rules" or reason in ("robots_disallow", "robots_unavailable"):
        return _rules(reason, failure.get("rules", {}))
    if reason == "time_limit":
        return "collection_deadline", "unresolved", "review_request_time_budget"
    if stage == "browser_start":
        return "browser_start_failed", "scraper", "check_chromium_installation"
    if stage == "dns":
        dns = failure.get("dns_error")
        if dns in ("timeout", "temporary_failure"):
            return "dns_temporary_failure", "unresolved", "check_resolver_availability"
        if dns in ("name_not_found", "no_addresses"):
            return "dns_no_address", "unresolved", "verify_hostname_and_dns_records"
        return "dns_resolver_error", "unresolved", "check_dns_resolver"
    if stage == "address_policy":
        return "address_rejected", "policy", "use_approved_public_address"
    if stage == "scope" or reason == "out_of_scope":
        return "out_of_scope", "policy", "review_destination_within_scope"
    if reason == "potential_write_action":
        return "potential_write_action", "policy", "use_read_only_source"
    if stage == "request" and reason in ("challenge", "authentication_required", "forbidden"):
        return "access_hold", "policy", "review_existing_access_hold"
    if reason == "challenge":
        if stage == "render":
            return "rendered_challenge", "external", "complete_authorized_verification"
        if stage in ("document", "response_body", "content"):
            return "document_challenge", "external", "complete_authorized_verification"
    if reason == "rate_limited":
        return "rate_limited", "external", "wait_for_cooldown"
    if reason == "authentication_required":
        if status == 511:
            return "network_auth", "external", "check_network_authentication"
        return "authentication_required", "external", "confirm_authorized_access"
    if reason == "forbidden" and stage in ("document", "response_body", "content") and status is not None:
        if status == 200:
            return "denial_page", "external", "ask_publisher_about_access"
        return "document_forbidden", "external", "ask_publisher_about_access"
    # Explicit access holds survive a body read failure. Other partial bodies
    # cannot establish that the requested resource is missing.
    if stage == "response_body" or last.get("body_incomplete"):
        return "body_incomplete", "unresolved", "inspect_interrupted_transfer"
    if stage == "before_headers" and reason == "network_error" and status is None:
        return _before_headers(last)
    if stage == "document":
        if reason == "not_found" and status == 410:
            return "gone", "external", "look_for_published_replacement"
        if reason == "not_found" and status == 404:
            return "not_found", "external", "check_current_published_address"
        if reason == "server_error" and isinstance(status, int) and 500 <= status < 600:
            return "server_error", "external", "check_service_status"
        if reason == "http_error" and status == 400:
            if failure.get("kpsdk_interstitial") is True and last.get("state") == "http_error":
                return "access_interstitial", "external", "ask_publisher_about_access"
            return "bad_request", "unresolved", "check_request_format"
        if reason == "http_error":
            return "http_error", "unresolved", "review_http_response"
    if reason == "soft_404":
        return "possible_missing_page", "unresolved", "confirm_page_identity"
    if reason == "application_error":
        return "application_error", "unresolved", "review_error_page"
    if reason == "render_failed":
        return "render_failed", "unresolved", "inspect_render_diagnostics"
    if reason == "truncated":
        return "truncated", "policy", "review_response_size_limit"
    if reason in ("redirect_loop", "redirect_limit", "invalid_redirect"):
        return "redirect_failed", "unresolved", "review_redirect_chain"
    return "unknown", "unresolved", "review_acquisition_trace"


def _valid_hop(hop: object) -> bool:
    if not isinstance(hop, dict):
        return False
    status = hop.get("status_code")
    return status is None or (isinstance(status, int) and 100 <= status < 600)


def diagnose_failure(failure: dict) -> dict:
    """Verification counts proven access interstitials and challenges, regardless of solvability."""
    trace = failure.get("document_trace", [])
    last = trace[-1] if isinstance(trace, list) and trace else {}
    if not isinstance(trace, list) or not _valid_hop(last) or not _valid_hop(failure.get("rules", {})):
        failure, last = {}, {}
    problem, responsibility, action = _classify(failure, last)
    return {
        "problem": problem,
        "responsibility": responsibility,
        "verification": problem in _VERIFICATION_STOPS,
        "action": action,
        "transient": transient_read(failure),
    }
