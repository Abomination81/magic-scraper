"""
Search-form / filter decoder — figure out which filter combo yields the data.
============================================================================
So much scraping time is spent staring at a search page with dropdowns and
filters, guessing which combination returns the rows you want. This decodes the
form automatically:

  • enumerate every control (select/checkbox/radio/text) and its OPTION DOMAIN
    (all states in the state dropdown, all categories, etc.)
  • classify each: required vs optional, single vs multi, "All"/blank shortcut
  • map fields → the request (GET query params or POST body) + method/action
  • emit a HARVEST PLAN: the cheapest enumeration that covers everything —
    prefer a single "All"/blank submit; else iterate the smallest partitioning
    filter (fewest values) and page each.

Deterministic. No LLM. Feed it HTML (or a URL); get back a ready plan.
"""

from __future__ import annotations

import itertools
from urllib.parse import urljoin

from bs4 import BeautifulSoup

# option labels/values that mean "return everything"
_ALL_TOKENS = ("all", "any", "-- all --", "select all", "", "0", "*", "%", "none",
               "-- select --", "-1", "show all", "everything")


def decode_form(html: str, base_url: str = "") -> dict:
    """Analyze every search form on the page into a structured spec + harvest plan."""
    soup = BeautifulSoup(html, "html.parser")
    forms = []
    for i, form in enumerate(soup.find_all("form")):
        spec = _analyze_form(form, base_url, i)
        if spec["controls"]:
            forms.append(spec)
    # pick the most data-search-y form (most select/option controls)
    best = max(forms, key=lambda f: f["_score"], default=None)
    return {"forms": forms, "primary_form": best,
            "harvest_plan": _plan(best) if best else None}


def _analyze_form(form, base_url, idx) -> dict:
    action = form.get("action") or ""
    method = (form.get("method") or "GET").upper()
    controls = []
    score = 0

    for el in form.find_all(["select", "input", "textarea"]):
        tag = el.name
        name = el.get("name") or el.get("id") or ""
        if not name:
            continue
        itype = (el.get("type") or tag).lower()
        if itype in ("submit", "button", "reset", "image", "hidden"):
            if itype == "hidden":
                controls.append({"name": name, "kind": "hidden",
                                 "value": el.get("value", ""), "required": True})
            continue

        ctrl = {"name": name, "kind": tag if tag != "input" else itype,
                "required": el.has_attr("required")}
        if tag == "select":
            opts = []
            for o in el.find_all("option"):
                opts.append({"value": o.get("value", o.get_text(strip=True)),
                             "label": o.get_text(strip=True)})
            ctrl["options"] = opts
            ctrl["option_count"] = len(opts)
            ctrl["multiple"] = el.has_attr("multiple")
            ctrl["all_option"] = _find_all_option(opts)
            score += 3 + min(len(opts), 50) * 0.1
        elif itype in ("checkbox", "radio"):
            ctrl["value"] = el.get("value", "on")
            score += 1
        else:  # text/search/number/date
            ctrl["input_type"] = itype
            score += 0.5
        controls.append(ctrl)

    return {"index": idx, "action": urljoin(base_url, action) if base_url else action,
            "method": method, "controls": controls, "_score": score}


def _find_all_option(opts):
    """Return the option value that means 'everything', if present."""
    for o in opts:
        lab = (o.get("label") or "").strip().lower()
        val = str(o.get("value", "")).strip().lower()
        if lab in _ALL_TOKENS or val in _ALL_TOKENS:
            return o
    return None


def _plan(form: dict) -> dict:
    """Emit the cheapest enumeration plan that covers all data."""
    if not form:
        return None
    selects = [c for c in form["controls"] if c.get("kind") == "select"]

    # 1. Best case: every required select has an "All"/blank → one submit gets all
    all_shortcut = {}
    covered = True
    for c in selects:
        if c.get("required"):
            if c.get("all_option"):
                all_shortcut[c["name"]] = c["all_option"]["value"]
            else:
                covered = False
    if covered and selects:
        return {
            "strategy": "single_submit_all",
            "note": "Every required filter has an 'All'/blank option — one request "
                    "returns the full dataset. Then use max_page_size to pull all rows.",
            "params": all_shortcut,
            "method": form["method"], "action": form["action"],
        }

    # 2. Else: iterate the smallest-cardinality select (fewest requests), page each
    partitionable = [c for c in selects if 1 < c.get("option_count", 0) <= 500]
    if partitionable:
        smallest = min(partitionable, key=lambda c: c["option_count"])
        return {
            "strategy": "iterate_smallest_filter",
            "note": f"No global 'All' — iterate the smallest filter '{smallest['name']}' "
                    f"({smallest['option_count']} values), paging each selection. This is "
                    "the minimal request count and needs no dedup.",
            "iterate_field": smallest["name"],
            "iterate_values": [o["value"] for o in smallest["options"]
                               if o["value"] and o["label"].strip().lower() not in _ALL_TOKENS][:500],
            "other_filters": [c["name"] for c in selects if c["name"] != smallest["name"]],
            "method": form["method"], "action": form["action"],
            "estimated_requests": smallest["option_count"],
        }

    # 3. Only text search → suggest prefix enumeration (a-z)
    text_inputs = [c for c in form["controls"] if c.get("kind") in ("text", "search")]
    if text_inputs:
        return {"strategy": "text_prefix_enumeration",
                "note": "Only free-text search — use autocomplete_enumerate on the "
                        "endpoint (a-z → aa-zz) rather than digit-prefix brute force.",
                "search_field": text_inputs[0]["name"],
                "method": form["method"], "action": form["action"]}
    return {"strategy": "manual", "note": "No enumerable filters detected."}


def cartesian_plan(form: dict, fields: list) -> dict:
    """
    For cases needing a filter COMBINATION, compute the full Cartesian product of
    the given select fields' values (bounded). Returns the param dicts to submit.
    """
    selects = {c["name"]: c for c in form["controls"] if c.get("kind") == "select"}
    domains = []
    for f in fields:
        c = selects.get(f)
        if not c:
            return {"error": f"'{f}' is not a select in this form"}
        domains.append([(f, o["value"]) for o in c["options"]
                        if o["value"] and o["label"].strip().lower() not in _ALL_TOKENS])
    combos = [dict(combo) for combo in itertools.product(*domains)]
    return {"combinations": combos[:2000], "count": len(combos),
            "fields": fields, "capped": len(combos) > 2000}
