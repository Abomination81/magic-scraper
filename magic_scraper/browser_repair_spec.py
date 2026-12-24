"""Declared same-profile renewal contracts for durable browser exports."""

from urllib.parse import urlsplit
import json

from .credentials import fingerprint
from .sessions import ProfileLease
from .urls import normalize_url, fetch_url


def preparation_contract(request):
    return {
        k: v
        for k, v in request.model_dump().items()
        if not k.startswith("max_") and k not in {"timeout", "delay"}
    }


def validate_policy(request):
    repair = request.session_repair
    if repair is None:
        return
    if not request.capture_browser_files or not request.access_profile:
        raise ValueError("Browser renewal requires captured exports and a named access profile")
    if repair.credential_policy != "scoped" or not any(p.response_kind == "file" for p in repair.probes):
        raise ValueError("Browser renewal requires scoped preparation and a matching file probe")
    for key in ("access_profile", "profiles_dir", "allow_private", "respect_robots"):
        if getattr(request, key) != getattr(repair, key):
            raise ValueError("Browser renewal must use the exploration profile and network policy")
    hosts = {urlsplit(u).netloc for u in [request.url, *request.seed_urls]} | set(request.allowed_hosts)
    if hosts != {urlsplit(repair.url).netloc, *repair.allowed_hosts}:
        raise ValueError("Browser renewal must use the exploration host scope")
    for probe in repair.probes:
        if urlsplit(probe.url).netloc not in hosts:
            raise ValueError("Browser renewal probe is outside the exploration host scope")
        probe.body(repair.requests_dir)


def repair_transport(request):
    """Allow reading expired state only for a controller which renews before I/O."""
    from .transport import Transport

    validate_policy(request)
    lease = ProfileLease(request.access_profile, request.profiles_dir, allow_expired=True)
    try:
        if lease.data.get("credential_policy") != "scoped":
            raise ValueError("Automatic browser renewal requires a scoped saved profile")
        transport = Transport(request, profile=lease)
        transport.owns_profile = True
        return transport
    except BaseException:
        lease.close()
        raise


def probe_bindings(request, profile):
    repair = request.session_repair
    return {
        profile.operation_key(
            p.url, p.method, p.body(repair.requests_dir), p.encoding(repair.requests_dir)
        ): fingerprint(p.model_dump())
        for p in repair.probes
        if p.response_kind == "file"
    }


def export_context(url, method="GET", body=None, encoding=None):
    """Exact export selector, without pagination normalization or credential values."""
    from .arcgis_credentials import separate

    url, body, _, encoding = separate(fetch_url(normalize_url(url)), method, body, encoding)
    if method == "GET":
        body = None
    elif isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            pass
    return fingerprint([url, method, body, encoding])


def probe_contexts(request, profile):
    repair = request.session_repair
    return {
        (
            profile.operation_key(
                p.url, p.method, p.body(repair.requests_dir), p.encoding(repair.requests_dir)
            ),
            export_context(p.url, p.method, p.body(repair.requests_dir), p.encoding(repair.requests_dir)),
        )
        for p in repair.probes
        if p.response_kind == "file"
    }
