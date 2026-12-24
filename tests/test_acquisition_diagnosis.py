"""Offline acquisition receipts, including every round 10 stop reason."""

from copy import deepcopy
import json

import pytest

from magic_scraper.acquisition_diagnosis import diagnose_failure
from magic_scraper.acquisition_review import transient_read


def document(reason, status, *, stage="document", **details):
    hop = dict(state=reason, status_code=status, **details)
    return dict(stage=stage, reason=reason, document_trace=[hop])


@pytest.mark.parametrize(
    "state,status,problem,action,transient",
    [
        ("forbidden", 403, "rules_forbidden", "ask_publisher_about_rules_access", False),
        ("authentication_required", 511, "rules_network_auth", "check_network_authentication", False),
        ("server_error", 523, "rules_server_error", "check_rules_service_status", True),
        ("network_error", None, "rules_no_headers", "check_rules_connectivity", True),
        ("challenge", 403, "rules_challenge", "request_authorized_rules_verification", False),
        ("rate_limited", 429, "rules_rate_limited", "wait_for_cooldown", False),
        ("accessible", 200, "robots_disallow", "use_permitted_source", False),
    ],
)
def test_rules_after_redirect(state, status, problem, action, transient):
    reason = {"challenge": "challenge", "rate_limited": "rate_limited", "accessible": "robots_disallow"}
    failure = {
        "stage": "site_rules",
        "reason": reason.get(state, "robots_unavailable"),
        "rules": {"state": state, "status_code": status},
        "earlier_rules": {"state": "invalid_rules_response", "status_code": 200},
        "document_trace": [{"state": "accessible", "status_code": 301}],
    }
    responsibility = {"accessible": "policy", "network_error": "unresolved"}.get(state, "external")
    assert diagnose_failure(failure) == {
        "problem": problem,
        "responsibility": responsibility,
        "action": action,
        "verification": state == "challenge",
        "transient": transient,
    }


@pytest.mark.parametrize(
    "reason,status,problem,responsibility",
    [
        ("not_found", 404, "not_found", "external"),
        ("not_found", 410, "gone", "external"),
        ("forbidden", 200, "denial_page", "external"),
        ("forbidden", 403, "document_forbidden", "external"),
        ("challenge", 403, "document_challenge", "external"),
        ("authentication_required", 401, "authentication_required", "external"),
        ("http_error", 400, "bad_request", "unresolved"),
        ("soft_404", 200, "possible_missing_page", "unresolved"),
        ("server_error", 503, "server_error", "external"),
        ("server_error", 501, "server_error", "external"),
        ("not_found", 503, "unknown", "unresolved"),
    ],
)
def test_final_document_evidence(reason, status, problem, responsibility):
    failure = document(reason, status)
    failure["document_trace"].insert(0, {"state": "accessible", "status_code": 301})
    if reason == "not_found":
        failure["resource"] = "gone" if status == 410 else "not_found"
    result = diagnose_failure(failure)
    assert (result["problem"], result["responsibility"]) == (problem, responsibility)
    assert result["verification"] is (reason == "challenge")
    assert result["transient"] is (reason == "server_error" and status == 503)


def test_challenge_detected_only_after_rendering():
    failure = document("accessible", 200, stage="render")
    failure.update(reason="challenge", rendering={"challenge_stage": "rendered_dom", "documents_rendered": 1})
    assert diagnose_failure(failure)["verification"] is True
    assert diagnose_failure(failure)["problem"] == "rendered_challenge"


@pytest.mark.parametrize(
    "browser,error,problem,transient",
    [
        ("net::ERR_HTTP2_PROTOCOL_ERROR", "NetworkError", "http2_protocol_error", True),
        ("net::ERR_NAME_NOT_RESOLVED", "ConnectError", "dns_resolution_failed", True),
        ("net::ERR_CERT_DATE_INVALID", "NetworkError", "tls_error", True),
        ("BlockedByClient", "ChromiumBlockedError", "browser_blocked", False),
        (None, "DocumentResponseTimeoutError", "headers_timeout", True),
        ("Failed", "RemoteProtocolError", "no_headers", True),
        ("Unknown", "UnknownError", "no_headers", False),
    ],
)
def test_before_headers_uses_last_attempt_and_shared_retry_rule(browser, error, problem, transient):
    failure = document("network_error", None, stage="before_headers", browser_reason=browser, error=error)
    failure["document_trace"].insert(0, {"state": "network_error", "error": "NetworkError"})
    failure["transient"] = not transient
    result = diagnose_failure(failure)
    assert result["problem"] == problem
    assert result["responsibility"] == "unresolved"
    assert result["verification"] is False
    assert result["transient"] is transient_read(failure) is transient


@pytest.mark.parametrize("status", [200, 404, 410, 503])
def test_interrupted_payload_is_not_a_missing_resource_or_a_header_timeout(status):
    failure = document(
        "network_error", status, stage="response_body", body_incomplete=True, error="DocumentBodyTimeoutError"
    )
    rules = {"stage": "site_rules", "reason": "robots_unavailable", "rules": failure["document_trace"][0]}
    for receipt, expected in [(failure, "body_incomplete"), (rules, "rules_incomplete")]:
        result = diagnose_failure(receipt)
        assert result["problem"] == expected and result["responsibility"] == "unresolved"
        assert not result["transient"] and not result["verification"]


@pytest.mark.parametrize("reason,status", [("challenge", 200), ("rate_limited", 429), ("forbidden", 403)])
def test_interrupted_payload_preserves_explicit_access_stop(reason, status):
    complete = document(reason, status)
    interrupted = document(reason, status, stage="response_body", body_incomplete=True, error="ReadError")
    assert diagnose_failure(interrupted) == diagnose_failure(complete)


@pytest.mark.parametrize(
    "error,problem,transient",
    [
        ("timeout", "dns_temporary_failure", True),
        ("temporary_failure", "dns_temporary_failure", True),
        ("name_not_found", "dns_no_address", False),
        ("no_addresses", "dns_no_address", False),
        ("resolver_error", "dns_resolver_error", False),
    ],
)
def test_dns_is_not_an_address_policy_block(error, problem, transient):
    result = diagnose_failure(dict(stage="dns", reason="address_rejected", dns_error=error))
    assert (result["problem"], result["responsibility"]) == (problem, "unresolved")
    assert result["transient"] is transient


@pytest.mark.parametrize(
    "stage,reason,responsibility,action",
    [
        ("scope", "out_of_scope", "policy", "review_destination_within_scope"),
        ("address_policy", "address_rejected", "policy", "use_approved_public_address"),
        ("browser_start", "browser_start_failed", "scraper", "check_chromium_installation"),
        ("render", "render_failed", "unresolved", "inspect_render_diagnostics"),
        ("request", "challenge", "policy", "review_existing_access_hold"),
    ],
)
def test_local_and_policy_stops(stage, reason, responsibility, action):
    failure = dict(stage=stage, reason=reason, document_trace=[])
    if stage == "scope":
        failure["document_trace"].append({"state": "accessible", "status_code": 301})
    result = diagnose_failure(failure)
    assert (result["responsibility"], result["action"]) == (responsibility, action)
    assert not result["verification"] and not result["transient"]


def test_untrusted_details_cannot_set_codes_or_escape_into_output():
    secret = "https://private.invalid/?token=net::ERR_HTTP2_PROTOCOL_ERROR"
    failure = document("network_error", None, stage="before_headers", browser_reason=secret, error=secret)
    failure.update(host=secret, rendering={"challenge_stage": secret}, action=secret, transient=True)
    original = deepcopy(failure)
    result = diagnose_failure(failure)
    assert failure == original
    assert result["problem"] == "no_headers" and not result["verification"]
    assert "private" not in json.dumps(result)
    assert diagnose_failure({"stage": secret, "reason": secret}) == diagnose_failure({})


@pytest.mark.parametrize(
    "details",
    [
        {"document_trace": {"status_code": 403}},
        {"document_trace": [None]},
        {"document_trace": [{"status_code": [503]}]},
        {"rules": "private"},
        {"rules": {"status_code": {"token": "private"}}},
    ],
)
def test_malformed_receipts_stay_unresolved(details):
    failure = dict(stage="document", reason="forbidden", **details)
    assert diagnose_failure(failure) == diagnose_failure({})


def test_earlier_missing_response_does_not_override_a_failed_replacement():
    failure = document("server_error", 503)
    failure["document_trace"].insert(0, {"state": "not_found", "status_code": 404})
    assert diagnose_failure(failure)["problem"] == "server_error"


def test_rules_hold_is_not_a_new_verification_response():
    failure = dict(stage="site_rules", reason="challenge", rules={"state": "challenge", "status_code": None})
    result = diagnose_failure(failure)
    assert result["problem"] == "rules_access_hold" and result["verification"] is False


@pytest.mark.parametrize(
    ("kind", "issue"), [("ReadTimeout", "headers_timeout"), ("ConnectTimeout", "connection_failed")]
)
async def test_httpx_timeout_provenance_without_private_error_detail(kind, issue):
    import httpx
    from test_acquisition_failure import read

    def serve(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        raise getattr(httpx, kind)("sensitive error message")

    response = await read(serve)
    receipt = response["acquisition_failure"]
    assert receipt["document_trace"][-1]["timeout_type"] == kind
    assert receipt["diagnosis"]["problem"] == issue
    assert "sensitive" not in str(receipt) and not receipt["transient"]


@pytest.mark.parametrize(
    ("widget", "contents", "notice"),
    [
        ("punish-component", "", True),
        ("punish-component", "This item is no longer available", False),
        ("contact-form", "", False),
    ],
)
async def test_empty_verification_widget_needs_both_signals(widget, contents, notice, tmp_path, monkeypatch):
    from magic_scraper import keychain_results
    from test_product_release import read

    monkeypatch.setattr(keychain_results, "ROOT", tmp_path)
    markup = f'<body><{widget}></{widget}>{contents}<script src="/CAPTCHA/widget.js"></script></body>'
    result = await read(markup)
    assert (result["sniper"].get("no_match_reason") == "verification_notice") is notice
    assert result["requests"] == 2
    if notice:
        assert result["recovery"]["action"] == "manual_review"
