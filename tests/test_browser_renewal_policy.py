"""Public schema compatibility, exact selector matching and renewal admission."""

import pytest

from magic_scraper.browser_repair_spec import export_context, validate_policy
from magic_scraper.credentials import request_context
from magic_scraper.explore import ExploreRequest
from magic_scraper.explore_durable import stable_request
from test_browser_renewal import request


@pytest.mark.parametrize(
    "field,value",
    [
        ("capture_browser_files", False),
        ("access_profile", None),
        ("repair_profile", "other"),
        ("repair_scope", ["other.test"]),
        ("repair_policy", "legacy_origin"),
        ("repair_probes", []),
    ],
)
def test_policy_rejects_unsafe_or_unverifiable_scope_before_io(tmp_path, field, value):
    req = request("https://fixture.test", tmp_path / "profiles")
    if field == "repair_profile":
        req.session_repair.access_profile = value
    elif field == "repair_scope":
        req.session_repair.allowed_hosts = value
    elif field == "repair_policy":
        req.session_repair.credential_policy = value
    elif field == "repair_probes":
        req.session_repair.probes = value
    else:
        setattr(req, field, value)
    with pytest.raises(ValueError, match="renewal"):
        validate_policy(req)
    assert not list(tmp_path.iterdir())


def test_export_context_does_not_treat_another_page_or_post_as_verified():
    one, two = "https://fixture.test/export?page=1", "https://fixture.test/export?page=2"
    assert request_context(one) == request_context(two)  # Reusable credential scope.
    assert export_context(one) != export_context(two)  # Exact file evidence.
    assert export_context(one, "POST", '{"region":"a"}') != export_context(one, "POST", {"region": "b"})
    assert export_context(one, "POST", '{"region":"a"}') == export_context(one, "POST", {"region": "a"})


def test_absent_policy_keeps_old_identity_and_only_runtime_budgets_may_increase(tmp_path):
    assert "session_repair" not in ExploreRequest(url="https://fixture.test").model_dump()
    req = request("https://fixture.test", tmp_path / "profiles")
    before = stable_request(req.model_dump())
    req.max_session_repairs = 3
    req.max_session_repair_attempts = 10
    req.session_repair.max_seconds = 120
    req.session_repair.max_requests = 200
    assert stable_request(req.model_dump()) == before
    req.session_repair.probes[0].file.expected_prefix_hex = "ff"
    assert stable_request(req.model_dump()) != before
