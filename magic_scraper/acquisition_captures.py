"""Immutable captured-request imports and durable browser workflow children."""

from pathlib import Path
from urllib.parse import urlsplit

from .batch_spec import digest
from .captures import ApiCapture, canonical_collection
from .explore import ExploreRequest
from .explore_durable import stable_request
from .recipes import canonical
from .request_templates import load_request, save_request


def in_scope(a, url):
    d = a.request.discovery
    return urlsplit(url).netloc in {
        urlsplit(d.url).netloc,
        *d.allowed_hosts,
        *(urlsplit(u).netloc for u in d.seed_urls),
    }


def captured_handoffs(a, path, requests_dir, source, read_post_refs=()):
    owned = a.directory / "requests"
    a.snapshots.check_path(owned)
    identity = a.store.get("contract")["profile_identity"]
    for ordinal, raw in a.jsonl(path):
        capture = ApiCapture.model_validate(raw)
        if capture.profile_identity != identity:
            raise ValueError("Captured API access identity differs from the workflow profile")
        ref = capture.request_ref
        # A saved input remains usable if its external template directory later disappears.
        existing = owned / (ref + ".json")
        template = load_request(ref, owned if existing.exists() else requests_dir)
        if not in_scope(a, template["url"]):
            raise ValueError("Captured API endpoint is outside discovery scope")
        copied = save_request(
            template["url"],
            template["method"],
            template["body"],
            owned,
            body_encoding=template.get("body_encoding", "json"),
        )
        assert copied == ref
        a.snapshots.pin(owned / (ref + ".json"))
        association = {
            **source,
            "capture": capture.id,
            **({"ordinal": ordinal} if "input" in source else {}),
            "action": capture.action,
            "source_url": capture.source_url,
            "evidence": capture.evidence_id,
            "request_ref": ref,
        }
        if not a.request.collect_apis:
            continue
        try:
            recipe = canonical_collection(capture, owned, owned, allow_read_post=ref in read_post_refs)
        except ValueError as exc:
            a.issue(
                digest(canonical(association)),
                "captured_api_requires_review",
                {**association, "detail": str(exc)[:500]},
            )
            continue
        a.snapshots.pin(owned / (recipe.request_ref + ".json"))
        a.enqueue("api", recipe.model_dump(), association, source.get("browser_job", ""))


def initialize_captures(a):
    for spec in a.request.capture_imports:
        source = {"kind": "api_captures", **spec.model_dump()}
        source["path"] = str(Path(spec.path).expanduser().absolute())
        key = digest(canonical(source))
        if a.store.read("input", key) is None:
            receipt = a.snapshots.capture(source["path"])
            captured_handoffs(a, receipt["path"], spec.requests_dir, {"input": key}, spec.read_post_refs)
            a.store.put("input", key, {"id": key, "source": source, "snapshot": receipt})
    a.browser_requests = {}
    for spec in a.request.browser_jobs:
        if not in_scope(a, spec.url) or any(not in_scope(a, u) for u in spec.seed_urls):
            raise ValueError("Browser job seed is outside discovery scope")
        values = a.options(spec)
        values["requests_dir"] = str(a.directory / "requests")
        stable = stable_request(values)
        key = a.enqueue("browser", {"request": stable}, {"kind": "browser_seed", "url": spec.url})
        a.browser_requests[key] = values


def browser_request(a, job):
    values = a.browser_requests.get(job["id"], job["spec"]["request"])
    return ExploreRequest.model_validate(a.options(ExploreRequest.model_validate(values)))


def browser_handoffs(a, job, artifacts):
    from .acquisition_browser_files import browser_file_handoffs

    browser_file_handoffs(a, job, artifacts)
    source = {"browser_job": job["id"]}
    if job["spec"]["request"].get("discover_popups"):
        source["browser_report"] = artifacts["browser_report"]
    if "captures" in artifacts:
        # The browser's exact endpoint read grants become exact captured-reference grants.
        allowed = set(job["spec"]["request"]["allowed_read_posts"])
        refs = []
        if allowed:
            for _, raw in a.jsonl(artifacts["captures"]["path"]):
                capture = ApiCapture.model_validate(raw)
                template = load_request(capture.request_ref, a.directory / "requests")
                p = urlsplit(template["url"])
                if f"{p.scheme}://{p.netloc}{p.path}" in allowed:
                    refs.append(capture.request_ref)
        captured_handoffs(a, artifacts["captures"]["path"], a.directory / "requests", source, refs)
    a.add_handoff(
        {"path": artifacts["browser_report"]["path"], "kind": "discovery", "base_url": ""},
        source,
    )
