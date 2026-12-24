"""
Embedded app-state extraction — the data SPAs hand you for free in the HTML.
===========================================================================
Modern sites (Next.js, Nuxt, SvelteKit, Redux/Apollo apps) hydrate the page from
a JSON blob embedded right in the HTML — often the ENTIRE dataset the page shows,
pre-structured, before any API call fires. Most scrapers parse the rendered DOM
and miss it entirely. This grabs it:

  • __NEXT_DATA__            (Next.js — usually the whole page's props/data)
  • __NUXT__ / nuxt payload  (Nuxt)
  • window.__INITIAL_STATE__ / __PRELOADED_STATE__ (Redux/Vuex SSR)
  • __APOLLO_STATE__         (Apollo GraphQL cache — normalized entities)
  • <script type="application/json"> and application/ld+json blobs
  • self.__next_f / SvelteKit / Remix payloads
  • large JSON assigned to window.* globals

Then flattens the nested state into candidate record lists. Deterministic. No LLM.
"""

from __future__ import annotations

import json
import re

from bs4 import BeautifulSoup


# window global assignments carrying JSON state
_GLOBAL_PATTERNS = [
    (r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*[;<]', "__INITIAL_STATE__"),
    (r'window\.__PRELOADED_STATE__\s*=\s*(\{.*?\})\s*[;<]', "__PRELOADED_STATE__"),
    (r'window\.__APOLLO_STATE__\s*=\s*(\{.*?\})\s*[;<]', "__APOLLO_STATE__"),
    (r'window\.__NUXT__\s*=\s*(\{.*?\})\s*[;<]', "__NUXT__"),
    (r'window\.__data\s*=\s*(\{.*?\})\s*[;<]', "__data"),
    (r'__INITIAL_DATA__\s*=\s*(\{.*?\})\s*[;<]', "__INITIAL_DATA__"),
]


def extract(html: str) -> dict:
    """
    Extract every embedded JSON-state blob from an HTML string and flatten the
    biggest record collections found.

    Returns { blobs: {name: parsed}, record_sets: [{path, count, sample}],
              total_records, sources }.
    """
    result = {"blobs": {}, "record_sets": [], "total_records": 0, "sources": []}
    soup = BeautifulSoup(html, "html.parser")

    # --- 1. __NEXT_DATA__ (id="__NEXT_DATA__", type application/json) ---
    nd = soup.find("script", id="__NEXT_DATA__")
    if nd and nd.string:
        _add_blob(result, "__NEXT_DATA__", nd.string)

    # --- 2. Any <script type="application/json"> (Nuxt, SvelteKit, generic) ---
    for s in soup.find_all("script", attrs={"type": "application/json"}):
        if s.get("id") == "__NEXT_DATA__":
            continue
        name = s.get("id") or s.get("data-name") or "application/json"
        if s.string and len(s.string) > 30:
            _add_blob(result, name, s.string)

    # --- 3. window.* global assignments (Redux/Vuex/Apollo SSR) ---
    scripts_text = "\n".join(s.string or "" for s in soup.find_all("script"))
    for pat, name in _GLOBAL_PATTERNS:
        for m in re.finditer(pat, scripts_text, flags=re.DOTALL):
            _add_blob(result, name, _balance_json(m.group(1)))

    # --- 3b. Inertia.js stuffs the WHOLE page object into data-page="{...}" ---
    for el in soup.find_all(attrs={"data-page": True}):
        dp = el.get("data-page")
        if dp and dp.strip().startswith("{"):
            _add_blob(result, "inertia_data_page", dp)
    # generic data-* JSON attributes (data-props, data-state, data-json)
    for el in soup.find_all(True):
        for attr in ("data-props", "data-state", "data-json", "data-component-props"):
            v = el.get(attr)
            if v and v.strip().startswith(("{", "[")) and len(v) > 30:
                _add_blob(result, f"attr:{attr}", v)

    # --- 3c. Next.js App Router streaming chunks: self.__next_f.push([1,"..."]) ---
    chunks = re.findall(r'self\.__next_f\.push\(\[\d+,\s*"((?:[^"\\]|\\.)*)"\]\)', scripts_text)
    if chunks:
        joined = "".join(_unescape_js(ch) for ch in chunks)
        # RSC payload embeds JSON fragments; pull the largest balanced objects
        for obj in _extract_json_fragments(joined)[:5]:
            _add_blob(result, "next_f_rsc", obj)

    # --- 4. __APOLLO_STATE__ inside application/json or inline ---
    #    (already covered by globals + next_data; normalized entities flattened below)

    # --- Flatten: find the biggest lists of homogeneous dicts across all blobs ---
    for name, blob in result["blobs"].items():
        for path, records in _find_record_lists(blob):
            if len(records) >= 2:
                result["record_sets"].append({
                    "blob": name, "path": path, "count": len(records),
                    "fields": list(records[0].keys())[:40],
                    "sample": records[0],
                })
                result["total_records"] += len(records)

    # Apollo cache: normalized entities are a dict of {Typename:id -> obj}
    apollo = result["blobs"].get("__APOLLO_STATE__")
    if isinstance(apollo, dict):
        entities = [v for k, v in apollo.items()
                    if isinstance(v, dict) and v.get("__typename")]
        if len(entities) >= 2:
            by_type = {}
            for e in entities:
                by_type.setdefault(e["__typename"], []).append(e)
            for t, recs in by_type.items():
                result["record_sets"].append({
                    "blob": "__APOLLO_STATE__", "path": f"@type={t}",
                    "count": len(recs), "fields": list(recs[0].keys())[:40],
                    "sample": recs[0],
                })
                result["total_records"] += len(recs)

    result["record_sets"].sort(key=lambda r: r["count"], reverse=True)
    result["record_sets"] = result["record_sets"][:30]
    result["sources"] = list(result["blobs"].keys())
    return result


def _add_blob(result, name, raw):
    parsed = _safe_json(raw)
    if parsed is not None:
        # avoid clobbering; keep the larger one under the same name
        if name in result["blobs"]:
            name = f"{name}_{len(result['blobs'])}"
        result["blobs"][name] = parsed


def _safe_json(raw):
    if not raw:
        return None
    raw = raw.strip()
    try:
        return json.loads(raw)
    except Exception:
        # sometimes wrapped like JSON.parse("...") or has trailing junk
        try:
            return json.loads(_balance_json(raw))
        except Exception:
            return None


def _balance_json(s: str):
    """Trim a string to its first balanced {...} or [...] object."""
    s = s.strip()
    if not s or s[0] not in "{[":
        # find first brace
        i = min([p for p in (s.find("{"), s.find("[")) if p >= 0] or [0])
        s = s[i:]
    if not s:
        return s
    open_ch = s[0]
    close_ch = "}" if open_ch == "{" else "]"
    depth, in_str, esc = 0, False, False
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return s[: i + 1]
    return s


def _unescape_js(s: str) -> str:
    try:
        return s.encode().decode("unicode_escape")
    except Exception:
        return s.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")


def _extract_json_fragments(text: str) -> list:
    """Pull balanced {...} / [...] JSON objects out of a mixed string (RSC payloads)."""
    out = []
    i = 0
    while i < len(text) and len(out) < 20:
        ch = text[i]
        if ch in "{[":
            frag = _balance_json(text[i:])
            if frag and len(frag) > 40 and _safe_json(frag) is not None:
                out.append(frag)
                i += len(frag)
                continue
        i += 1
    return out


def _find_record_lists(obj, path="$", depth=0, out=None):
    """Recursively find lists of homogeneous dicts (candidate record sets)."""
    if out is None:
        out = []
    if depth > 8:
        return out
    if isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if len(dicts) >= 2 and len(dicts) / max(len(obj), 1) > 0.6:
            # flatten scalar fields of each record
            flat = []
            for d in dicts:
                fd = {k: v for k, v in d.items()
                      if isinstance(v, (str, int, float, bool)) or v is None}
                if fd:
                    flat.append(fd)
            if len(flat) >= 2:
                out.append((path, flat))
        for i, x in enumerate(obj[:50]):
            _find_record_lists(x, f"{path}[{i}]", depth + 1, out)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _find_record_lists(v, f"{path}.{k}", depth + 1, out)
    return out
