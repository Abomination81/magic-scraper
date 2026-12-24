"""Turn a completed page run into a bounded, auditable result."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, ParserRejectedMarkup

from ..acquisition_diagnosis import diagnose_failure
from ..keychain_results import brief, save_index, start_run, write_sections
from ..models import Observation
from ..page_audit import coverage, strict_review
from ..page_delta import compute_delta
from ..product_review import hold_product, review_product
from ..page_extract import absolute
from ..page_recipes import record_recipe
from ..page_sniper import (
    apply_sniper_schema,
    normalize_records,
    populated,
    quality_scorecard,
)
from ..urls import origin, safe_url
from .progress import PageRun
from .records import preview

NEXT_TOOL = {
    "file_requires_download": "collect_site",
    "not_found": "resolve_resource",
    "soft_404": "resolve_resource",
    "authentication_required": "prepare_access_profile",
    "challenge": "prepare_access_profile",
    "empty_page": "explore_site",
    "search_requires_input": "extract_saved_html",
    "results_unavailable": "explore_site",
    "no_selector_matches": "explore_site",
    "truncated": "download_resource",
    "unresolved_pagination": "harvest_api",
    "duplicate_page": "discover_apis",
    "pagination_loop": "discover_apis",
}


def _summary(run: PageRun) -> dict:
    plan = run.plan
    transport = run.discovery.transport
    status = (
        "ok"
        if run.stop in ("no_next_link", "selection_read") and not run.failed_render
        else "partial"
        if run.pages
        else "failed"
    )
    if (
        run.stop in ("empty_page", "no_selector_matches", "results_unavailable", "search_requires_input")
        and len(run.pages) == 1
    ):
        status = "no_match"
    if not run.pages and not run.errors:
        run.errors.append({"url": safe_url(run.target), "reason": run.stop})
    summary = dict(
        status=status,
        stop=run.stop,
        pages=len(run.pages),
        requests=transport.requests,
        bytes=transport.bytes,
        whole_site_complete=False,
        errors=run.errors,
    )
    if run.rendering is not None:
        summary["rendering"] = run.rendering
    if run.listing_recovery:
        summary["listing_recovery"] = run.listing_recovery
    if plan.revalidate:
        summary["revalidation"] = transport.revalidation_stats()
    _recovery(run, summary)
    if not run.pages and (
        run.observation or run.document_trace or run.stop in ("browser_start_failed", "time_limit")
    ):
        summary["acquisition_failure"] = _acquisition_failure(run, summary)
    return summary


def _kpsdk_interstitial(obs: Observation) -> bool:
    """Recognize only a complete, script-only 400 after acquisition has stopped."""
    if (
        obs.status_code != 400
        or obs.state != "http_error"
        or obs.truncated
        or obs.incomplete_status_code is not None
        or obs.error
        or len(obs.body) > 16_384
        or "window.KPSDK" not in obs.body
        or obs.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/html"
        or not {"x-kpsdk-ct", "x-kpsdk-r"} <= {name.lower() for name, _ in obs.response_header_pairs}
    ):
        return False

    try:
        soup = BeautifulSoup(obs.body, "html.parser")
    except ParserRejectedMarkup:
        return False
    if soup.body is None or soup.get_text(strip=True):
        return False
    # Reject examples, inert containers and other page content even when text is empty.
    if any(tag.name not in {"html", "head", "body", "script"} for tag in soup.find_all(True)):
        return False
    scripts = soup.find_all("script")
    if len(scripts) != 2 or any(script.parent is not soup.body for script in scripts):
        return False
    for script in scripts:
        if script.get("type", "").strip().lower() not in ("", "text/javascript", "application/javascript"):
            return False
    bootstrap, loader = scripts
    if bootstrap.has_attr("src") or (loader.string or "").strip():
        return False
    if not re.match(r"\s*window\.KPSDK\s*=\s*[^\s=>;]", bootstrap.string or ""):
        return False
    try:
        src = urlsplit(loader.get("src", ""))
    except ValueError:
        return False
    return src.scheme in ("", "http", "https") and "x-kpsdk-im" in parse_qs(src.query)


def _acquisition_failure(run: PageRun, summary: dict) -> dict:
    """Preserve document hops separately from site rules and rendered-page failures."""
    rendering = run.rendering or {}
    status = run.observation.status_code if run.observation else None
    if run.stop == "browser_start_failed":
        stage = "browser_start"
    elif (
        run.stop.startswith("robots_")
        or rendering.get("challenge_stage") == "rules_response"
        or (run.stop in ("rate_limited", "challenge") and run.rules_recovery.get("state") == run.stop)
    ):
        stage = "site_rules"
    elif run.stop == "out_of_scope":
        stage = "scope"
    elif rendering.get("challenge_stage") == "rendered_dom" or run.stop == "render_failed":
        stage = "render"
    elif run.document_trace and run.document_trace[-1].get("body_incomplete"):
        stage = "response_body"
    elif run.stop == "network_error" and status is None:
        stage = "before_headers"
    elif status is not None:
        stage = "document" if not 200 <= status < 300 or run.stop == run.observation.state else "content"
    else:
        stage = "request"
    result = {
        "stage": stage,
        "reason": run.stop,
        "host": urlsplit(run.observation.url if run.observation else run.target).hostname,
        "document_trace": run.document_trace,
    }
    if run.stop == "address_rejected":
        if error := run.discovery.transport.dns_errors.get(result["host"]):
            result.update(stage="dns", dns_error=error)
        else:
            result["stage"] = "address_policy"
    if rendering:
        result["rendering"] = {
            key: rendering[key]
            for key in (
                "started",
                "document_requests",
                "documents_rendered",
                "challenge_stage",
                "retried_errors",
                "http2_recovery",
            )
            if key in rendering
        }
    if stage == "site_rules":
        recovery = summary.get("recovery", {})
        rules = recovery.get("rules", recovery) if run.stop in ("challenge", "rate_limited") else recovery
        if run.stop == "robots_disallow":
            rules = run.discovery.rules_failure(run.observation.url)
        result["rules"] = {
            k: rules[k]
            for k in (
                "state",
                "status_code",
                "error",
                "body_incomplete",
                "redirect_host",
                "redirect_to_rules",
            )
            if k in rules
        }
        if run.rules_recovery and run.rules_recovery != rules:
            result["earlier_rules"] = run.rules_recovery
    if run.stop == "not_found" and status in (404, 410):
        result["resource"] = "gone" if status == 410 else "not_found"
    if stage == "document" and run.stop == "http_error" and _kpsdk_interstitial(run.observation):
        result["kpsdk_interstitial"] = True
    result["diagnosis"] = diagnose_failure(result)
    result["transient"] = result["diagnosis"]["transient"]
    return result


def _recovery(run: PageRun, summary: dict) -> None:
    plan = run.plan
    transport = run.discovery.transport
    if run.stop.startswith("tableau_"):
        summary["suggested_tool"] = (
            "harvest_api" if run.stop == "tableau_reader_limit" else "inspect_tableau_view"
        )
    if run.stop in NEXT_TOOL:
        summary["suggested_tool"] = NEXT_TOOL[run.stop]
    if run.stop in ("challenge", "authentication_required"):
        summary["recovery"] = {
            "action": "interactive_verification",
            "tool": "prepare_access_profile",
            "headed": True,
            "hint": "Complete the site prompt in a visible browser. Supply a scoped profile and a ready_selector for the verified page, then retry the pending URL.",
        }
    elif run.stop in ("robots_disallow", "robots_unavailable"):
        summary["recovery"] = {
            "action": "use_published_data_source"
            if run.stop == "robots_disallow"
            else "check_rules_availability"
        }
        if run.stop == "robots_unavailable":
            summary["recovery"].update(run.discovery.rules_failure(run.observation.url))
    elif run.stop == "rate_limited":
        summary["recovery"] = {"action": "wait_for_cooldown"}
    if run.rules_recovery:
        if "recovery" in summary:
            summary["recovery"]["rules"] = run.rules_recovery
        else:
            summary["recovery"] = {"action": "check_rules_availability", **run.rules_recovery}
    if run.stop == "challenge" and urlsplit(plan.request.url).hostname in {"openlibrary.org", "dblp.org"}:
        summary["recovery"]["public_metadata"] = {
            "tool": "read_public_catalog",
            "catalog": "internet_archive"
            if urlsplit(plan.request.url).hostname == "openlibrary.org"
            else "crossref",
            "scope": "Independent bibliographic metadata only. The requested page remains unavailable.",
        }
    # Saved pages stay intact if the next page requires a new session.
    if run.pages and run.target and run.stop in ("challenge", "authentication_required", "rate_limited"):
        resume = safe_url(run.target)
        if len(resume) <= 1500 and "REDACTED" not in resume and transport.in_scope(run.target):
            summary["continuation"] = {"url": resume, "htmx": run.htmx}


def _page_details(run: PageRun, summary: dict) -> None:
    plan = run.plan
    if plan.fields:
        summary["populated"] = {
            key: sum(populated(record.get(key)) for record in run.sections["records"]) for key in plan.fields
        }
    if any(page["warnings"] for page in run.pages) and summary["status"] == "ok":
        summary["status"] = "partial"
    if run.sections.get("pagination"):
        summary["pagination"] = run.sections["pagination"][-1]
    if run.sections.get("network"):
        summary["network"] = [
            {k: v for k, v in source.items() if k in ("section", "row_path", "rows", "selected")}
            for source in run.sections["network"][:10]
        ]
    if run.sections.get("downloads"):
        summary["downloads"] = run.sections["downloads"][:3]
    if run.sections.get("datasets"):
        summary["datasets"] = run.sections["datasets"][:5]
        summary["suggested_tool"] = "harvest_api"
    if run.sections.get("diagnostics"):
        summary["diagnostics"] = run.sections["diagnostics"][:8]
    _sitemaps(run, summary)
    if run.failed_render:
        summary["suggested_tool"] = "explore_site"


def _sitemaps(run: PageRun, summary: dict) -> None:
    plan = run.plan
    transport = run.discovery.transport
    policy = run.discovery.robots.get(origin(plan.request.url))
    declared = set()
    if policy and run.pages[0]["kind"] == "html":
        for entry in policy.sitemaps:
            target_map = absolute(entry, origin(plan.request.url) + "/robots.txt")
            if target_map and transport.in_scope(target_map) and target_map != plan.request.url:
                declared.add(safe_url(target_map)[:1500])
            if len(declared) >= 5:
                break
    elif run.pages[0]["kind"] in ("urlset", "sitemapindex"):
        for entry in run.sections.get("records", []):
            value = entry.get("loc")
            if not isinstance(value, str) or not transport.in_scope(value):
                continue
            if run.pages[0]["kind"] == "sitemapindex" or urlsplit(value).path.rstrip("/").split("/")[
                -1
            ].lower() in ("sitemap", "sitemap.xml"):
                declared.add(safe_url(value)[:1500])
            if len(declared) >= 5:
                break
    if declared:
        summary["sitemaps"] = sorted(declared)
    elif run.pages[0]["kind"] == "html" and run.stop in ("empty_page", "results_unavailable"):
        summary["sitemap_candidate"] = origin(plan.request.url) + "/sitemap.xml"


def _missing_offer(run: PageRun, summary: dict) -> None:
    """Explain an empty product projection without retrying or changing access decisions."""
    first = run.pages[0]
    original = urlsplit(run.plan.request.url).path.rstrip("/")
    destination = urlsplit(first["url"]).path.rstrip("/")
    title = " ".join(first["title"].split()).casefold()
    if "empty_verification_widget" in first["warnings"] or title in {
        "are you a robot?",
        "вы не робот?",
        "êtes-vous un robot?",
        "sind sie ein roboter?",
    }:
        reason, action = "verification_notice", "manual_review"
    elif original and original != destination:
        reason = (
            "product_redirect_to_home" if destination in ("", "/index.html") else "product_redirect_unmatched"
        )
        action = "verify_product_destination"
    elif run.stop == "empty_page" and any(
        warning.startswith("browser_additional_navigation:") for warning in first["warnings"]
    ):
        reason, action = "empty_after_navigation", "review_page_navigation"
    elif run.sections.get("event_details"):
        reason, action = "event_without_product", "review_event_details"
    elif any(
        item.get("host") == urlsplit(first["url"]).hostname
        and item.get("type") in ("fetch", "xhr")
        and item.get("reason") == "not_found"
        for item in run.sections.get("diagnostics", [])
    ):
        reason, action = "missing_data_request", "review_network_diagnostics"
    elif "scripted_page_without_records" in first["warnings"]:
        reason, action = "scripted_page_without_records", "review_page_rendering"
    else:
        return
    first["warnings"].append(reason)
    summary["sniper"]["no_match_reason"] = reason
    summary.setdefault("recovery", {"action": action})


async def _project(run: PageRun, summary: dict) -> None:
    plan = run.plan
    first = run.pages[0]
    run.sections["pages"] = run.pages
    if plan.want_schema:
        expected_gtin = getattr(plan, "expected_gtin", "")
        if expected_gtin:
            from ..product_gtin import check_gtin

            gtin_check = check_gtin(run.sections, expected_gtin)
        sniper_report = await asyncio.to_thread(
            apply_sniper_schema,
            run.sections,
            plan.want_schema,
            method=first["method"],
            kind=first["kind"],
            normalize=plan.normalize,
            field_paths=plan.field_paths,
            verified_listing=bool(getattr(run, "listing_recovery", {}).get("verified")),
        )
        summary["sniper"] = sniper_report
        review_product(run, sniper_report)
        if expected_gtin:
            if sniper_report.get("selected_source") != "product_details":
                gtin_check = "unverified"
            sniper_report["gtin_check"] = gtin_check
            if gtin_check != "verified" and run.sections.get("records"):
                sniper_report.setdefault("identity_issue", "gtin_" + gtin_check)
                sniper_report["product_review"] = (
                    "different_item" if gtin_check == "mismatch" else "conflicting_fields"
                )
        if (
            len(run.pages) == 1
            and first["kind"] == "html"
            and {"price", "sku"} <= plan.want_schema.keys()
            and not run.sections.get("records")
            and not run.sections.get("product_details")
        ):
            _missing_offer(run, summary)
        if (
            run.stop == "results_unavailable"
            and sniper_report.get("selected_source") == "product_details"
            and run.sections.get("records")
        ):
            # An unrelated, empty search widget can coexist with a usable product.
            run.stop = summary["stop"] = "selection_read"
            summary["status"] = "partial"
            if summary.get("suggested_tool") == NEXT_TOOL["results_unavailable"]:
                summary.pop("suggested_tool")
    elif plan.normalize and run.sections.get("records"):
        run.sections["records"] = await asyncio.to_thread(normalize_records, run.sections["records"])
    summary["quality"] = await asyncio.to_thread(
        quality_scorecard,
        first["method"],
        first["kind"],
        run.sections,
        plan.want_schema or plan.fields,
        summary.get("sniper", {}).get("source_rows"),
    )
    if plan.want_schema and sniper_report["selected_source"]:
        summary["quality"]["source_tier"] = sniper_report["source_tier"]
    summary.update(
        title=first["title"],
        engine=first["engine"],
        kind=first["kind"],
        method=first["method"],
        warnings=sorted({warning for page in run.pages for warning in page["warnings"]})[:20],
        url=first["url"][:1500],
    )
    if run.target and run.stop in (
        "page_limit",
        "interactive_pagination",
        "pagination_loop",
        "time_limit",
        "budget_exhausted",
    ):
        summary["remaining_url"] = safe_url(run.target)[:1500]


async def _review(run: PageRun, summary: dict) -> None:
    plan = run.plan
    required_fields = plan.required_fields
    # Resolve completeness before comparing snapshots. Incomplete reads cannot establish removals.
    if plan.strict:
        required_fields = list(
            dict.fromkeys(
                [
                    *(required_fields or []),
                    *(
                        k
                        for k in (plan.want_schema or plan.fields or {})
                        if k not in (plan.nullable_fields or [])
                    ),
                ]
            )
        )
    summary["coverage"] = await asyncio.to_thread(
        coverage,
        summary,
        run.sections,
        key_field=plan.key_field,
        expected_total=plan.expected_total,
        required_fields=required_fields,
    )
    hold_product(summary, run.sections)
    if plan.strict:
        strict_review(summary, run.sections)
        if plan.nullable_fields:
            summary["strict"]["nullable_fields"] = plan.nullable_fields
    if plan.since_run and summary.get("product_hold"):
        summary["delta"] = dict(
            status="unavailable", reason="product_review_required", since_run=plan.since_run
        )
    elif plan.since_run and plan.strict and not summary["strict"]["accepted"]:
        summary["delta"] = dict(
            status="unavailable", reason="strict_review_required", since_run=plan.since_run
        )
    elif plan.since_run:
        delta_summary, delta_sections = await asyncio.to_thread(
            compute_delta,
            run.sections.get("records", []),
            plan.since_run,
            plan.key_field,
            current_complete=summary["status"] == "ok",
            projection=summary.get("sniper"),
        )
        summary["delta"] = delta_summary
        for sec_name, sec_rows in delta_sections.items():
            run.sections[sec_name] = sec_rows


async def _save_recipe(run: PageRun, summary: dict) -> None:
    plan = run.plan
    first = run.pages[0]
    # A deliberately bounded sample can teach a recipe. A failed quality check cannot.
    learnable = summary["status"] == "ok" or (run.stop == "page_limit" and not summary["warnings"])
    if plan.remember_api and run.sections.get("records") and not learnable:
        summary["recipe"] = dict(reused=run.recipe_reused, saved=False, reason="incomplete_run")
    elif plan.remember_api and run.sections.get("records"):
        recipe_report = await asyncio.to_thread(
            record_recipe,
            plan.request.url,
            kind=first["kind"],
            method=first["method"],
            source_tier=summary["quality"]["source_tier"],
            rows=run.sections["records"],
            api_url=run.winning_api_url,
            row_path=run.winning_row_path,
            healed=run.recipe_healed,
        )
        if recipe_report:
            if run.recipe_reused:
                recipe_report["reused"] = True
            summary["recipe"] = recipe_report


def _continuation(run: PageRun, summary: dict) -> None:
    plan = run.plan
    if summary["coverage"]["more_pages"]:
        info = summary.get("pagination", {})
        if info.get("source") == "tableau" and info.get("parameter") and run.stop == "page_limit":
            summary["continuation"] = {
                "url": summary["url"],
                "tableau": {"parameters": {info["parameter"]: info["page"] + 1}},
            }
            if plan.tableau:
                choice = plan.tableau.model_dump(exclude_defaults=True)
                choice["parameters"] = {**plan.tableau.parameters, info["parameter"]: info["page"] + 1}
                if plan.tableau.selection_order and info["parameter"] not in plan.tableau.parameters:
                    choice["selection_order"].append({"kind": "parameter", "name": info["parameter"]})
                summary["continuation"]["tableau"] = choice
        elif (
            summary.get("remaining_url")
            and len(safe_url(run.target)) <= 1500
            and "REDACTED" not in summary["remaining_url"]
        ):
            summary["continuation"] = {"url": summary["remaining_url"], "htmx": run.htmx}


async def finish(run: PageRun) -> dict:
    summary = _summary(run)
    if not run.pages:
        return summary
    _page_details(run, summary)
    await _project(run, summary)
    await _review(run, summary)
    await _save_recipe(run, summary)
    _continuation(run, summary)
    path = start_run()
    receipts = await asyncio.to_thread(write_sections, path, run.sections)
    if run.replay is not None:
        summary["replay"] = await run.replay.verified_capture(path, run, summary, receipts)
    result = brief(save_index(path, summary, receipts))
    result["preview"] = {
        key: preview(run.sections[key], count)
        for key, count in (("records", 5), ("text", 40), ("document", 1), ("links", 4))
        if run.sections.get(key)
    }
    return result
