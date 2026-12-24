"""Distinguish a Web Forms search surface from records. Never serialize form state."""

import hashlib
from pathlib import Path
import re

from .batch import no_symlink
from .keychain_results import brief, save_index, start_run, write_sections
from .page_tables import read_table, text_of
from .urls import normalize_url, safe_url


def webforms(soup, base, page):
    form = soup.select_one('form[method="post" i]')
    if not form or not form.select_one('input[name="__VIEWSTATE"],input[name="__EVENTVALIDATION"]'):
        return False
    table = form.find(
        "table", id=re.compile(r"(?:tblResults|SearchResults|ResultsGrid|gvResults|grdResults)$", re.I)
    )
    # Detail panels frequently put several label/value pairs on the same physical row.
    details = {}
    for tr in form.select("tr")[:3000]:
        cells = tr.find_all(["th", "td"], recursive=False)
        if len(cells) < 2 or len(cells) % 2 or any(c.find(["input", "table", "form"]) for c in cells):
            continue
        for a, b in zip(cells[::2], cells[1::2]):
            label = text_of(a)
            if not label.endswith(":") or len(label) > 90:
                continue
            value = text_of(b)
            if value:
                details[label[:-1].strip()] = value[:4000]
    labels = {k.lower() for k in details}
    if "entity name" in labels and labels.intersection(
        {"file number", "entity number", "registration number"}
    ):
        page.records("registry_details", [details])
        return True
    if table is None:
        return False
    page.sections["forms"] = [
        {
            "kind": "webforms_search",
            "method": "POST",
            "controls": [
                i["id"] for i in form.select('input[type="text" i][id], input[type="search" i][id]')[:30]
            ],
            "verification_present": bool(form.select_one('[id*="captcha" i], [class*="captcha" i]')),
            "submitted": False,
        }
    ]
    header = table.find("tr")
    if header and all(c.find(["b", "strong"]) for c in header.find_all("td", recursive=False)):
        for cell in header.find_all("td", recursive=False):
            cell.name = "th"
    rows, _, _ = read_table(table, base)
    if rows:
        page.records("registry_results", rows)
        if table.select_one('a[href^="javascript:" i],a[onclick]'):
            page.warnings.append("detail_requires_browser_interaction")
    else:
        page.warnings.append("search_requires_input")
    return True


def saved_page(html_file, source_url):
    from dataclasses import asdict

    from .page_extract import extract_html, selectors
    from .product_canonical import suggest_product_canonicals

    path = Path(html_file)
    if not path.is_absolute() or path.suffix.lower() not in (".html", ".htm"):
        raise ValueError("Use an absolute path to an authorized saved HTML page")
    no_symlink(path)
    if not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError("Expected an HTML file up to 8 MB")
    url = normalize_url(source_url)
    with path.open("rb") as f:
        raw = f.read(8_000_001)
    if len(raw) > 8_000_000:
        raise ValueError("File too large")
    markup = raw.decode("utf-8-sig")
    page = extract_html(markup, url, selectors("", {}, ""))
    suggestions = suggest_product_canonicals(url, markup)
    if suggestions:
        page.sections["canonical_candidates"] = [
            {**asdict(item), "live_verified": False} for item in suggestions
        ]
    status = "partial" if page.warnings else "ok"
    if "search_requires_input" in page.warnings:
        status = "no_match"
    root = start_run()
    summary = dict(
        status=status,
        engine="saved_html",
        url=safe_url(url),
        method=page.method,
        requests=0,
        warnings=page.warnings,
        source_sha256=hashlib.sha256(raw).hexdigest(),
        whole_site_complete=False,
    )
    return brief(save_index(root, summary, write_sections(root, page.sections)))
