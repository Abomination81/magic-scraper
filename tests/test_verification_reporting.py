"""The local test endpoint and the solver report different facts."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from magic_scraper.captcha_tool import CaptchaRequest, _TestReceipt


URL = "http://fixture.localhost:8080/form"
ENDPOINT = "/integration/check"


@pytest.mark.parametrize(
    ("url", "path", "private"),
    [
        ("https://example.org", ENDPOINT, True),
        ("http://localhost.example.org", ENDPOINT, True),
        (URL, ENDPOINT, False),
        (URL, "//other.test", True),
        (URL, "/../verify", True),
        (URL, "/verify?password=example", True),
    ],
)
def test_test_endpoint_is_limited_to_explicit_loopback(url, path, private):
    with pytest.raises(ValidationError):
        CaptchaRequest(url=url, allow_private=private, test_verification_path=path)


class Page:
    def __init__(self):
        self.url = URL
        self.main_frame = SimpleNamespace(url=self.url)

    def on(self, name, callback):
        assert name == "response"
        self.callback = callback

    def remove_listener(self, name, callback):
        assert name == "response" and self.callback == callback
        self.callback = None

    def respond(self, status=200, length="0", url="http://fixture.localhost:8080" + ENDPOINT, **options):
        req = dict(method="POST", frame=self.main_frame, resource_type="fetch", redirected_from=None)
        req.update(options)
        self.callback(
            SimpleNamespace(
                url=url, status=status, headers={"content-length": length}, request=SimpleNamespace(**req)
            )
        )


@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        ([{}], "accepted"),
        ([{"status": 403}], "rejected"),
        ([{"status": 500}], "invalid_response"),
        ([{"length": "2048"}], "invalid_response"),
        ([{"method": "GET"}], "unobserved"),
        ([{"frame": object()}], "unobserved"),
        ([{"redirected_from": object()}], "unobserved"),
        ([{"url": "http://fixture.localhost:8081" + ENDPOINT}], "unobserved"),
        ([{"url": "http://fixture.localhost:8080/other"}], "unobserved"),
        ([{}, {"status": 403}], "ambiguous"),
        ([], "unobserved"),
    ],
)
async def test_application_status_never_claims_a_solver_success(replies, expected):
    page = Page()
    req = CaptchaRequest(url=URL, allow_private=True, test_verification_path=ENDPOINT)
    receipt = _TestReceipt(page, req)
    for reply in replies:
        page.respond(**reply)
    result = {"solved": False, "solve_note": "unavailable"}
    await receipt.report(result, 0.01)
    assert result["verification"]["state"] == expected
    assert result["solved"] is (expected == "accepted")
    assert result["solver_solved"] is False and result["solver_note"] == "unavailable"
    assert page.callback is None


async def test_leaving_loopback_invalidates_receipt():
    page = Page()
    req = CaptchaRequest(url=URL, allow_private=True, test_verification_path=ENDPOINT)
    receipt = _TestReceipt(page, req)
    page.respond()
    page.url = "https://example.org/"
    result = {"solved": True, "solve_note": "claimed"}
    await receipt.report(result, 0.01)
    assert result["verification"]["state"] == "origin_changed"
    assert result["solved"] is False and result["solver_solved"] is True
