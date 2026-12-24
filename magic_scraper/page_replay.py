"""Opt-in, private extraction inputs. Replay has no transport or browser dependency."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import zip_longest
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

from .artifacts import atomic_write
from .batch import no_symlink
from .keychain_results import checked_file, encode, load_index, run_path
from .page_extract import extract_html, extract_page, selectors
from .page_sniper import parse_want_schema
from .page_sources import add_product_metadata, network_datasets
from .urls import clean, safe_url
from .replay_html import public_html

MAX_SNAPSHOT = 32_000_000
MAX_DIFFS = 25
FORMAT = 1
_COMPARE = ("records", "review_records", "product_details", "product_evidence", "event_details")
_REVIEW = (
    "product_review",
    "identity_issue",
    "gtin_check",
    "conflicting_fields",
    "missing_fields",
    "selected_source",
    "no_match_reason",
)


def _digest(text):
    return sha256(text.encode()).hexdigest()


@dataclass
class ReplayCapture:
    options: dict
    rendered_html: str | None = None
    product_matches: list[dict] = field(default_factory=list)

    @classmethod
    def from_plan(cls, plan):
        if (
            plan.request.max_pages != 1
            or plan.request.access_profile
            or plan.validated_actions
            or plan.tableau is not None
            or plan.revalidate
        ):
            raise ValueError(
                "Replay requires one public page without profiles, actions, Tableau or revalidation"
            )
        options = {
            k: getattr(plan, k)
            for k in (
                "row",
                "fields",
                "want_schema",
                "field_paths",
                "normalize",
                "fast_css",
                "strict",
                "key_field",
                "expected_total",
                "required_fields",
                "nullable_fields",
            )
        }
        if plan.expected_gtin:
            options["expected_gtin"] = plan.expected_gtin
        options["next_selector"] = plan.selection[2].pattern if plan.selection[2] else ""
        return cls(options)

    async def verified_capture(self, path, run, summary, receipts):
        """Decline captures whose privacy filtering would create false regressions."""
        receipt = await asyncio.to_thread(self.save, path, run)
        if receipt["status"] != "saved":
            return receipt
        try:
            check = await _replay(path, dict(summary, sections=receipts, replay=receipt))
            if check["status"] == "unchanged":
                return receipt
            reason = "snapshot_changed_extraction"
        except (OSError, ValueError, RecursionError, TypeError, KeyError, IndexError) as exc:
            reason = type(exc).__name__
        (path / "replay.json").unlink(missing_ok=True)
        return {"status": "unavailable", "reason": reason}

    def save(self, path: Path, run):
        first = run.pages[0]
        if len(run.pages) != 1 or first["kind"] != "html" or run.observation is None:
            return {"status": "unavailable", "reason": "not_single_html"}
        if run.observation.state != "accessible" or run.observation.truncated or run.failed_render:
            return {"status": "unavailable", "reason": "incomplete_or_restricted"}
        source = self.rendered_html if self.rendered_html is not None else run.observation.body
        if not source or run.stop == "extraction_output_limit":
            return {"status": "unavailable", "reason": "incomplete_input"}
        try:
            url = first["url"]
            request = safe_url(run.plan.request.url)
            if any("[REDACTED]" in unquote(x) for x in (url, request)):
                return {"status": "unavailable", "reason": "private_url"}
            html = public_html(source)
            payload = dict(
                format=FORMAT,
                run_id=path.name,
                html=html,
                url=url,
                requested_url=request,
                options=self.options,
                rendered=self.rendered_html is not None,
                metadata=clean(self.product_matches),
                verified_listing=bool(run.listing_recovery.get("verified")),
            )
            text = encode(payload)
            size = len(text.encode())
            if size > MAX_SNAPSHOT:
                return {"status": "unavailable", "reason": "snapshot_limit"}
            receipt = dict(
                status="saved",
                format=FORMAT,
                bytes=size,
                sha256=_digest(text),
                source_sha256=first["source_sha256"],
                snapshot_sha256=_digest(html),
            )
            if payload["rendered"]:
                receipt["rendered_sha256"] = _digest(source)
            atomic_write(path / "replay.json", text)
            return receipt
        except (OSError, ValueError, UnicodeError, RecursionError, TypeError) as exc:
            # A failed optional snapshot must not discard otherwise valid records.
            return {"status": "unavailable", "reason": type(exc).__name__}


def _section(path, index, name):
    receipt = index["sections"].get(name)
    if not receipt:
        return []
    with checked_file(path, receipt).open("rb") as stream:
        return [json.loads(line) for line in stream]


def read_snapshot(path, index):
    receipt = index["replay"]
    file = path / "replay.json"
    no_symlink(file)
    if not file.is_file() or file.stat().st_size != receipt["bytes"] or receipt["bytes"] > MAX_SNAPSHOT:
        raise ValueError("Missing or invalid replay snapshot")
    data = file.read_bytes()
    if sha256(data).hexdigest() != receipt["sha256"]:
        raise ValueError("Replay snapshot changed")
    saved = json.loads(data)
    if (
        saved["format"] != FORMAT
        or saved["run_id"] != path.name
        or _digest(saved["html"]) != receipt["snapshot_sha256"]
    ):
        raise ValueError("Invalid replay manifest")
    (first,) = _section(path, index, "pages")
    if first["source_sha256"] != receipt["source_sha256"] or first["url"] != saved["url"]:
        raise ValueError("Replay source does not match saved page")
    return saved, first


def _load(path, index):
    saved, first = read_snapshot(path, index)
    options = saved["options"]
    options["want_schema"] = parse_want_schema(options["want_schema"])
    selection = selectors(options["row"], options["fields"] or {}, options.pop("next_selector"))
    if saved["rendered"]:
        page = extract_html(saved["html"], saved["url"], selection)
        add_product_metadata(page, saved["metadata"])
        responses = _section(path, index, "network")
        if responses:
            for entry in responses:
                entry.pop("selected", None)
                entry.pop("secondary_products", None)
            network_datasets(
                page,
                saved["url"],
                responses,
                _section(path, index, "network_records"),
                explicit=any(selection[:2]),
            )
        page.sections["diagnostics"] = _section(path, index, "diagnostics")
    else:
        page = extract_page(
            saved["html"],
            saved["url"],
            {"content-type": "text/html"},
            selection,
            fast_css=options["fast_css"],
        )
    # Acquisition-only diagnostics belong to the recorded run. Recompute extraction decisions.
    for note in first["warnings"]:
        if note.startswith("browser_") or note == "scripted_page_without_records":
            page.warnings.append(note)
    first.update(title=page.title, kind=page.kind, method=page.method, warnings=page.warnings)
    plan = SimpleNamespace(request=SimpleNamespace(url=saved["requested_url"]), since_run="", **options)
    return SimpleNamespace(
        plan=plan,
        pages=[first],
        sections=page.sections,
        target=saved["url"],
        listing_recovery={"verified": saved["verified_listing"]},
        stop=index["stop"],
    )


def _same_json(a, b):
    # JSON distinguishes a boolean from a number even inside arrays and objects.
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_json(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_json(x, y) for x, y in zip(a, b))
    return a == b


def _compare(path, index, run, summary):
    changed = {}
    examples = []
    sections = _COMPARE
    if not (run.plan.want_schema or run.plan.fields or run.plan.row):
        sections += ("text", "links", "images", "tables", "metadata")
    for name in sections:
        before = _section(path, index, name)
        after = clean(run.sections.get(name, []))
        count = 0
        missing = object()
        for offset, (a, b) in enumerate(zip_longest(before, after, fillvalue=missing)):
            if _same_json(a, b):
                continue
            count += 1
            if len(examples) < MAX_DIFFS:
                item = dict(
                    section=name,
                    offset=offset,
                    change="added" if a is missing else "removed" if b is missing else "modified",
                )
                if isinstance(a, dict) and isinstance(b, dict):
                    item["fields"] = [
                        k[:100]
                        for k in sorted(a.keys() | b.keys())
                        if not _same_json(a.get(k, missing), b.get(k, missing))
                    ][:40]
                examples.append(item)
        if count:
            changed[name] = count
    decisions = [k for k in _REVIEW if index.get("sniper", {}).get(k) != summary.get("sniper", {}).get(k)]
    previous = index.get("sniper", {})
    if "offer_scope" in previous and previous["offer_scope"] != summary.get("sniper", {}).get("offer_scope"):
        decisions.append("offer_scope")
    if index.get("product_hold") != summary.get("product_hold"):
        decisions.append("product_hold")
    if index.get("strict") != summary.get("strict"):
        decisions.append("strict")
    return dict(
        run_id=path.name,
        status="changed" if changed or decisions else "unchanged",
        compared_sections=list(sections),
        changed_rows=changed,
        decision_changes=decisions,
        differences=examples,
        requests=0,
        snapshot_sha256=index["replay"]["snapshot_sha256"],
    )


async def replay_scrape(run_id: str) -> dict:
    """Re-run extraction offline. The baseline is read-only, including rows held for review."""
    path = run_path(run_id)
    index = await asyncio.to_thread(load_index, path)
    receipt = index.get("replay", {})
    if receipt.get("status") == "batch":
        return await _replay_batch(path, index)
    if receipt.get("status") != "saved":
        return dict(
            run_id=run_id, status="unavailable", reason=receipt.get("reason", "not_captured"), requests=0
        )
    return await _replay(path, index)


def batch_sources(path, index):
    """Validate the parent and every child receipt before evaluating a batch."""
    receipt = index.get("replay", {})
    if receipt.get("status") != "batch":
        raise ValueError("Use a captured batch run")
    sources = _section(path, index, "sources")
    if not 1 <= len(sources) <= 25 or len(sources) != receipt["sources"]:
        raise ValueError("Invalid replay batch manifest")
    for key in ("records", "text", "links"):
        if key in index["sections"]:
            checked_file(path, index["sections"][key])
    children = {}
    for source in sources:
        expected = source.get("replay", {})
        if expected.get("status") != "saved":
            continue
        child = source.get("run_id")
        if not child or child in children:
            raise ValueError("Invalid replay batch child")
        original = load_index(run_path(child))
        if original.get("replay") != expected or original["run_id"] != child:
            raise ValueError("Batch replay source changed")
        children[child] = original
    if len(children) != receipt["captured"]:
        raise ValueError("Invalid replay source count")
    return sources, children


async def _replay_batch(path, index):
    sources, children = await asyncio.to_thread(batch_sources, path, index)
    results = []
    for offset, source in enumerate(sources):
        child = source.get("run_id")
        expected = source.get("replay", {})
        if expected.get("status") != "saved":
            result = dict(
                status="unavailable", reason=expected.get("reason", source.get("stop", "not_captured"))
            )
        else:
            check = await _replay(run_path(child), children[child])
            result = {k: check[k] for k in ("status", "changed_rows", "decision_changes")}
        results.append(dict(offset=offset, run_id=child, **result))
    counts = Counter(r["status"] for r in results)
    status = "changed" if counts["changed"] else "unchanged"
    if counts["unavailable"] and not counts["changed"]:
        status = "partial" if counts["unchanged"] else "unavailable"
    return dict(run_id=path.name, status=status, requests=0, counts=dict(counts), sources=results)


async def _replay(path, index):
    from .pages.results import _project, _review

    run = await asyncio.to_thread(_load, path, index)
    summary = dict(
        status="ok" if run.stop in ("no_next_link", "selection_read") else "partial",
        stop=run.stop,
        pages=1,
        whole_site_complete=False,
    )
    await _project(run, summary)
    await _review(run, summary)
    return await asyncio.to_thread(_compare, path, index, run, summary)
