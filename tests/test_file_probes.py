# ruff: noqa: F401, F811
# Imported pytest fixtures are injected into test function parameters.

"""Scoped file probes prove byte contracts without weakening session gates."""

import hashlib
import json
import time
from contextlib import closing
import pytest
from magic_scraper.models import Observation
from magic_scraper.session_probe import SessionProbe
from magic_scraper.session_file_probe import verify_file_response
from magic_scraper.sessions import prepare_session, ProfileLease
from magic_scraper.access import AccessController
from magic_scraper.credentials import binding_key, request_context
from magic_scraper.urls import origin
from test_sessions import protected_site, prepare


def spec(**kw):
    return SessionProbe(
        url="https://example.test/export.csv",
        response_kind="file",
        file=dict(name="export.csv", expected_prefix_hex=b"id,value\n".hex(), **kw),
    )


def observation(body=b"id,value\n1,real\n", **kw):
    values = dict(
        requested_url="https://example.test/export.csv",
        url="https://example.test/export.csv",
        status_code=200,
        body_bytes=body,
        content_hash=hashlib.sha256(body).hexdigest(),
        size=len(body),
        state="accessible",
        headers={"content-type": "text/csv"},
    )
    values.update(kw)
    return Observation(**values)


def test_file_contract_uses_original_binary_bytes_and_excludes_them_from_reports():
    body = b"PAR1\x00\xff\x01\x80PAR1"
    probe = SessionProbe(
        url="https://example.test/file",
        response_kind="file",
        file=dict(
            name="file.parquet",
            expected_prefix_hex="50415231",
            expected_sha256=hashlib.sha256(body).hexdigest(),
        ),
    )
    obs = observation(body)
    assert verify_file_response(probe, obs)["bytes"] == len(body)
    assert "body_bytes" not in obs.model_dump() and "body" not in obs.model_dump()


@pytest.mark.parametrize(
    "changes,match",
    [
        ({"truncated": True}, "complete bounded"),
        ({"status_code": 206}, "complete bounded"),
        ({"size": 999}, "complete bounded"),
        ({"body_bytes": b"wrong"}, "complete bounded"),
    ],
)
def test_incomplete_or_different_response_is_rejected(changes, match):
    with pytest.raises(ValueError, match=match):
        verify_file_response(spec(), observation(**changes))


@pytest.mark.parametrize(
    "probe,obs,match",
    [
        (spec(), observation(b"<html><title>Sign in</title></html>"), "prefix"),
        (spec(content_types=["application/json"]), observation(), "content type"),
        (spec(min_bytes=100), observation(), "shorter"),
        (spec(expected_sha256="0" * 64), observation(), "SHA-256"),
    ],
)
def test_positive_contract_must_match(probe, obs, match):
    with pytest.raises(ValueError, match=match):
        verify_file_response(probe, obs)


def test_expected_html_prefix_cannot_bless_login_page():
    body = b"<html><title>Sign in</title><form><input type=password></form></html>"
    probe = SessionProbe(
        url="https://example.test/file",
        response_kind="file",
        file=dict(name="page.html", expected_prefix_hex=b"<html>".hex()),
    )
    with pytest.raises(ValueError, match="content rejected: authentication_required"):
        verify_file_response(probe, observation(body))


@pytest.mark.parametrize(
    "values",
    [
        dict(response_kind="file"),
        dict(response_kind="file", file=dict(name="x")),
        dict(file=dict(name="x", expected_prefix_hex="00")),
        dict(response_kind="file", file=dict(name="x", expected_prefix_hex="a")),
        dict(response_kind="file", file=dict(name="x", expected_prefix_hex="00"), row_path="/items"),
    ],
)
def test_invalid_file_probe_contracts_fail_early(values):
    with pytest.raises(ValueError):
        SessionProbe(url="https://example.test/file", **values)


async def test_real_cookie_and_header_bound_file_probe_and_failed_repair_rollback(protected_site, tmp_path):
    base, state = protected_site
    probe = SessionProbe(
        url=base + "/file",
        response_kind="file",
        file=dict(
            name="file.csv", expected_prefix_hex=b"protected-records\n".hex(), content_types=["text/csv"]
        ),
    )
    req = prepare(base, tmp_path, probes=[probe])
    good = await prepare_session(req)
    assert good["readiness"] == "http_probes_verified" and good["probes"][0]["response_kind"] == "file"
    assert good["probes"][0]["bytes"] == len(b"protected-records\n") * 4096
    with closing(ProfileLease("fixture", tmp_path)) as lease:
        identity = lease.data["id"]
        key = binding_key(identity, request_context(base + "/file"))
        assert not AccessController(lease.data["access"]).gate(base + "/file", key)
        saved = json.loads(lease.path.read_text())
    bad = req.model_copy(
        update={
            "probes": [
                probe.model_copy(update={"file": probe.file.model_copy(update={"expected_sha256": "0" * 64})})
            ]
        }
    )
    with pytest.raises(ValueError, match="SHA-256"):
        await prepare_session(bad)
    with closing(ProfileLease("fixture", tmp_path)) as lease:
        assert lease.data == saved and lease.data["id"] == identity


@pytest.mark.parametrize("hold", ["deadline", "native_metadata"])
async def test_file_preparation_cannot_erase_cooldown(protected_site, tmp_path, hold):
    base, state = protected_site
    req = prepare(
        base,
        tmp_path,
        probes=[
            SessionProbe(
                url=base + "/file",
                response_kind="file",
                file=dict(name="file.csv", expected_prefix_hex=b"protected-records\n".hex()),
            )
        ],
    )
    await prepare_session(req)
    with closing(ProfileLease("fixture", tmp_path)) as lease:
        lease.data["access"][origin(base)] = (
            {"retry_at": time.time() + 3600}
            if hold == "deadline"
            else {"native_retry_hold": "metadata_incomplete"}
        )
        lease.dirty = True
    before = (tmp_path / "fixture.json").read_bytes()
    hits = dict(state["hits"])
    with pytest.raises(ValueError, match="cooldown"):
        await prepare_session(req)
    assert before == (tmp_path / "fixture.json").read_bytes() and hits == dict(state["hits"])
