"""
Tableau extractor — pull a viz's UNDERLYING DATA via the vizql protocol.
=======================================================================
Tableau dashboards render data through an undocumented JSON protocol (`/vizql/`).
Instead of scraping the rendered pixels or brute-forcing search filters (the old
"6-digit → 5 → 4 → 3 → by-zip → dedupe" nightmare), this talks the protocol
directly:

  1. A headless browser establishes the guest session (handles the vizportal
     redirect + JS bootstrap) and we capture the `bootstrapSession` response —
     the full data model (data dictionary + every worksheet's rows).
  2. We parse it into DataFrames using the proven tableau-scraping parser.
  3. We read each filter's FULL domain (every state, every city…) straight from
     the data dictionary, then iterate real filter selections via vizql commands
     — a few hundred requests for the whole dataset, no dedup, no digit-walking.

Needs: patchright (browser) + tableauscraper (parser). Both installed.
"""

from __future__ import annotations

import json
import re
import time


async def _establish(url: str, wait_ms: int = 4000, set_state: str = "",
                     render_wait_s: int = 90) -> dict:
    """
    Load the viz in a headless browser, capture bootstrap + config + cookies.

    If `set_state` is given, change the State dropdown in the browser and WAIT for
    the (potentially heavy) async re-render to finish before returning — so the
    server session's current render reflects that state and httpx view-data then
    returns its data. This is how big states (California) are handled: the browser
    drives the async job; httpx does the fast extraction afterward.
    """
    from patchright.async_api import async_playwright
    import asyncio

    captured = {"bootstrap": None, "config": None, "cookies": {}, "host": "", "state_set": ""}
    from urllib.parse import urlparse
    p = urlparse(url)
    captured["host"] = f"{p.scheme}://{p.netloc}"

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        page = await b.new_page(viewport={"width": 1600, "height": 1000})

        async def on_resp(resp):
            if "/bootstrapSession/" in resp.url and captured["bootstrap"] is None:
                try:
                    captured["bootstrap"] = await resp.text()
                except Exception:
                    pass
        page.on("response", on_resp)

        await page.goto(url, wait_until="networkidle", timeout=45000)
        await asyncio.sleep(wait_ms / 1000)

        if set_state:
            captured["state_set"] = await _browser_set_state(page, set_state, render_wait_s)

        try:
            cfg = await page.eval_on_selector(
                "#tsConfigContainer", "el => el.value || el.textContent")
            if cfg:
                captured["config"] = json.loads(cfg)
        except Exception:
            pass
        for c in await page.context.cookies():
            captured["cookies"][c["name"]] = c["value"]
        await b.close()
    return captured


async def _browser_set_state(page, state: str, render_wait_s: int) -> str:
    """
    Change the State via its Tableau custom combobox and wait for the async
    re-render. The State control is a `tabComboBox` (not an HTML <select>): click
    it to open the menu, then click the target state.
    """
    import asyncio
    # 1. Find the combobox currently showing a state name (State control). Others
    #    show "(All)"/"None"; the State one shows the current state.
    opened = await page.evaluate("""(cur) => {
        const names = Array.from(document.querySelectorAll('.tabComboBoxName'));
        // the State combobox's value looks like a US state; click its button
        const target = names.find(n => (n.textContent||'').trim().length > 3
                        && !/^\\(All\\)$|^None$/.test((n.textContent||'').trim()));
        if (!target) return false;
        const box = target.closest('.tabComboBox') || target.parentElement;
        const btn = box.querySelector('.tabComboBoxButton') || box;
        btn.click();
        return true;
    }""", state)
    if not opened:
        return "could not locate State combobox"
    await asyncio.sleep(1.5)
    # 2. Click the target state in the opened menu
    clicked = await page.evaluate("""(state) => {
        const items = Array.from(document.querySelectorAll(
            '.tabMenuItemName, .tabMenuItem, [class*=MenuItem], .facetOverflow div'));
        const it = items.find(e => (e.textContent||'').trim() === state);
        if (it) { it.click(); return true; }
        return false;
    }""", state)
    if not clicked:
        # try typing into the combobox search then Enter
        try:
            await page.keyboard.type(state)
            await asyncio.sleep(1)
            await page.keyboard.press("Enter")
        except Exception:
            return f"opened State menu but could not select '{state}'"
    # Wait for the heavy async job to finish: poll until the "Working on it" /
    # processing overlay is gone AND the network settles.
    deadline = render_wait_s
    waited = 0
    while waited < deadline:
        await asyncio.sleep(3)
        waited += 3
        try:
            await page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass
        # busy overlay heuristics
        busy = await page.evaluate("""() => {
            const t = document.body ? document.body.innerText : '';
            return /Working on it|Processing request|Preparing result|Computing/i.test(t);
        }""")
        if not busy and waited >= 6:
            break
    await asyncio.sleep(2)
    return state


def _build_scraper(cap: dict):
    """Construct a TableauScraper populated from the browser-captured session."""
    import requests
    from tableauscraper import TableauScraper, utils

    ts = TableauScraper()
    ts.session = requests.Session()
    ts.session.headers.update({"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X "
                               "10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36"})
    for k, v in cap["cookies"].items():
        ts.session.cookies.set(k, v)
    ts.tableauData = cap["config"] or {}
    ts.host = cap["host"]

    # Parse the captured bootstrap (dual length-prefixed JSON) — same regex the lib uses
    r = cap["bootstrap"]
    m = re.search(r"\d+;({.*})\d+;({.*})", r, re.MULTILINE)
    if not m:
        raise RuntimeError("could not parse Tableau bootstrap payload")
    ts.info = json.loads(m.group(1))
    ts.data = json.loads(m.group(2))
    if "presModelMap" in ts.data.get("secondaryInfo", {}):
        pm = ts.data["secondaryInfo"]["presModelMap"]
        ts.dataSegments = pm["dataDictionary"]["presModelHolder"][
            "genDataDictionaryPresModel"]["dataSegments"]
        ts.parameters = utils.getParameterControlInput(ts.info)
    ts.dashboard = ts.info["sheetName"]
    ts.filters = utils.getFiltersForAllWorksheet(
        ts.logger, ts.data, ts.info, rootDashboard=ts.dashboard)
    return ts


async def extract(url: str, max_filter_values: int = 0, filter_field: str = "") -> dict:
    """
    Extract data from a Tableau viz.

    Args:
        url: the viz URL (embed params optional).
        filter_field / max_filter_values: if set, iterate that filter's full domain
            and collect data per selection (the right way to page a "search" viz).

    Returns { worksheets: {name: {columns, rows, n}}, filters, parameters, note }.
    """
    cap = await _establish(url)
    if not cap["bootstrap"]:
        return {"error": "no bootstrapSession captured — viz may need interaction or auth"}
    ts = _build_scraper(cap)

    wb = ts.getWorkbook()
    out = {"worksheets": {}, "filters": [], "parameters": [], "note": ""}
    for w in wb.worksheets:
        df = w.data
        out["worksheets"][w.name] = {
            "columns": list(df.columns),
            "n": len(df),
            "rows": df.head(50).to_dict("records"),
        }
    # surface filter domains (the enumeration targets — every state/city/etc.)
    for f in (ts.filters or []):
        if not isinstance(f, dict):
            continue
        vals = f.get("values") or f.get("selection") or f.get("filterValues") or []
        out["filters"].append({
            "worksheet": f.get("worksheet", "") or f.get("worksheetName", ""),
            "column": f.get("column", "") or f.get("columnName", "") or f.get("fieldCaption", ""),
            "values": vals[:500] if isinstance(vals, list) else [],
            "value_count": len(vals) if isinstance(vals, list) else 0,
        })
    for p in (ts.parameters or []):
        if isinstance(p, dict):
            pv = p.get("values") or []
            out["parameters"].append({"column": p.get("column", "") or p.get("parameterName", ""),
                                      "values": pv[:200] if isinstance(pv, list) else []})

    # optional: enumerate a filter's domain, collecting data per value
    if filter_field:
        out["enumerated"] = _enumerate(ts, wb, filter_field, max_filter_values)

    out["note"] = ("Full underlying data via vizql — no digit-prefix brute force. "
                   "Use filter domains above to enumerate every value.")
    return out


def _enumerate(ts, wb, field: str, cap: int) -> dict:
    """Iterate a filter's full value domain, collecting each selection's rows."""
    # find the worksheet + filter matching `field`
    target_ws = None
    values = []
    for f in (ts.filters or []):
        if field.lower() in (f.get("column", "").lower()):
            values = f.get("values") or []
            target_ws = f.get("worksheet", "")
            break
    if not target_ws or not values:
        return {"error": f"filter '{field}' not found", "available":
                [f.get("column") for f in (ts.filters or [])]}
    if cap:
        values = values[:cap]

    ws = wb.getWorksheet(target_ws)
    collected, errors = [], 0
    for v in values:
        try:
            wb2 = ws.setFilter(field, v)
            w2 = wb2.getWorksheet(target_ws)
            recs = w2.data.to_dict("records")
            for rec in recs:
                rec["_filter_value"] = v
            collected.extend(recs)
            time.sleep(0.2)  # polite pacing
        except Exception:
            errors += 1
    return {"field": field, "values_iterated": len(values),
            "rows_collected": len(collected), "errors": errors,
            "sample": collected[:20]}


async def capture_all_data(url: str, select_all_filters: bool = True,
                           wait_ms: int = 4000, max_selects: int = 60) -> dict:
    """
    Robust path for SEARCH/empty-until-query vizzes (like Montana FindAnEmployer):
    load the viz in a browser, then DRIVE every on-page dropdown/filter through its
    full value list, capturing + parsing every vizql data response. This gets the
    whole dataset via the coarsest partition (state → city) instead of the old
    "6-digit → 5 → 4 → 3 → zip → dedupe" brute force — ~1-2 orders of magnitude
    fewer requests, and no dedup because each selection returns its own real rows.

    Returns { records, n, responses_parsed, filters_driven }.
    """
    from patchright.async_api import async_playwright
    import asyncio

    all_rows, responses = [], 0

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        page = await b.new_page(viewport={"width": 1600, "height": 1000})

        async def on_resp(resp):
            nonlocal responses
            u = resp.url
            if "/vizql/" in u and any(k in u for k in ("bootstrap", "commands", "render", "sessions")):
                try:
                    txt = await resp.text()
                    recs = _parse_any_vizql(txt)
                    if recs:
                        all_rows.extend(recs)
                        responses += 1
                except Exception:
                    pass
        page.on("response", on_resp)

        await page.goto(url, wait_until="networkidle", timeout=45000)
        await asyncio.sleep(wait_ms / 1000)

        driven = 0
        if select_all_filters:
            # find native <select> dropdowns and iterate their options
            selects = await page.query_selector_all("select")
            for sel in selects[:6]:
                try:
                    opts = await sel.eval_on_selector_all(
                        "option", "els => els.map(o => o.value).filter(v => v)")
                except Exception:
                    opts = []
                for val in opts[:max_selects]:
                    try:
                        await sel.select_option(val)
                        await asyncio.sleep(0.6)
                        driven += 1
                    except Exception:
                        continue
        await b.close()

    # dedupe identical rows (some overlap across responses)
    seen, uniq = set(), []
    for r in all_rows:
        key = json.dumps(r, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    return {"records": uniq[:5000], "n": len(uniq), "responses_parsed": responses,
            "filters_driven": driven,
            "note": "Data captured via vizql during filter enumeration — no digit brute force."}


def _parse_any_vizql(text: str) -> list:
    """Extract row records from ANY vizql response (bootstrap or command)."""
    m = re.search(r"\d+;({.*})\d+;({.*})", text, re.MULTILINE)
    payloads = []
    if m:
        try:
            payloads = [json.loads(m.group(2))]
        except Exception:
            payloads = []
    else:
        try:
            payloads = [json.loads(text)]
        except Exception:
            return []
    rows = []
    for data in payloads:
        # walk for dataDictionary dataSegments (all column values) + vizData
        segs = _deep_find(data, "dataSegments")
        for seg in segs:
            if isinstance(seg, dict):
                for _, block in seg.items():
                    cols = block.get("dataColumns") if isinstance(block, dict) else None
                    if isinstance(cols, list):
                        # dataColumns: [{dataType, dataValues:[...]}]
                        columns = {c.get("dataType", f"c{i}"): c.get("dataValues", [])
                                   for i, c in enumerate(cols) if isinstance(c, dict)}
                        n = max((len(v) for v in columns.values()), default=0)
                        for i in range(min(n, 5000)):
                            rows.append({k: (v[i] if i < len(v) else None)
                                         for k, v in columns.items()})
    return rows


def _deep_find(obj, key, out=None):
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                out.append(v)
            else:
                _deep_find(v, key, out)
    elif isinstance(obj, list):
        for x in obj:
            _deep_find(x, key, out)
    return out


def _mp(fields: dict):
    """Build a multipart/form-data body for a vizql command."""
    bnd = "----abom81ScraperBoundary"
    lines = []
    for k, v in fields.items():
        lines += [f"--{bnd}", f'Content-Disposition: form-data; name="{k}"', "", str(v)]
    lines += [f"--{bnd}--", ""]
    return ("\r\n".join(lines)).encode(), f"multipart/form-data; boundary={bnd}"


def _deep_get(o, key, depth=0):
    if depth > 26:
        return None
    if isinstance(o, dict):
        for k, v in o.items():
            if k == key:
                return v
            r = _deep_get(v, key, depth + 1)
            if r is not None:
                return r
    elif isinstance(o, list):
        for x in o:
            r = _deep_get(x, key, depth + 1)
            if r is not None:
                return r
    return None


def _reconstruct_view_data(resp_text: str) -> dict:
    """Turn a get-view-data-dialog-tab-pres-model response into rows."""
    import json
    d = json.loads(resp_text)
    page = _deep_get(d, "viewDataTablePagePresModel")
    if not page:
        return {"rows": [], "total": 0, "columns": []}
    segs = _deep_get(page, "dataSegments") or {}
    # dictionary of formatted values (strings). Negative idxs = other dicts (numbers).
    cstr = []
    for sv in segs.values():
        for col in sv.get("dataColumns", []):
            if col.get("dataType") == "cstring":
                cstr.extend(col.get("dataValues", []))
    cols = page.get("viewDataColumnValuesPresModels", [])
    info = page.get("pageInfo", {})
    n = info.get("uRowCount", 0)
    names = [c.get("fieldCaption", f"col{i}").replace("ATTR(", "").replace("AVG(", "")
             .replace(")", "") for i, c in enumerate(cols)]
    rows = []
    for i in range(n):
        rec = {}
        for c, name in zip(cols, names):
            fv = c.get("formatValIdxs", [])
            idx = fv[i] if i < len(fv) else None
            rec[name] = cstr[idx] if (idx is not None and 0 <= idx < len(cstr)) else None
        rows.append(rec)
    return {"rows": rows, "total_dictionary_values": len(cstr),
            "columns": names, "page_rows": n, "pageInfo": info}


async def harvest_underlying(url: str, worksheet: str = "", dashboard: str = "",
                             top_n: int = 100000) -> dict:
    """
    Pull a Tableau viz's UNDERLYING DATA directly over HTTP via the "View Data"
    vizql commands — NO clicking, NO tabs, NO digit-prefix brute force. A browser
    establishes the guest session once (JS auth); everything after is pure httpx.

    Replays launch-hybrid-view-data-dialog → get-view-data-dialog-tab-pres-model
    and reconstructs the rows from the response's value dictionary + index arrays.

    `top_n` is the server row cap (Tableau's export limit). For datasets larger
    than the cap (e.g. California), use harvest_partitioned() to iterate a filter
    and keep each chunk under the cap.
    """
    import httpx
    cap = await _establish(url)
    cfg = cap.get("config") or {}
    sid = cfg.get("sessionid")
    vroot = cfg.get("vizql_root")
    host = cap["host"]
    if not (sid and vroot):
        return {"error": "could not establish vizql session"}

    # worksheet/dashboard from config if not given
    if not worksheet:
        worksheet = cfg.get("current_sheet_name") or _deep_get(cap, "sheetName") or ""
    dashboard = dashboard or worksheet
    base = f"{host}{vroot}/sessions/{sid}/commands/tabdoc"
    import json as _json
    vis = _json.dumps({"worksheet": worksheet, "dashboard": dashboard})
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "text/javascript"}

    async with httpx.AsyncClient(cookies=cap["cookies"], timeout=90, headers=headers,
                                 follow_redirects=True) as c:
        b1, ct1 = _mp({"dataProviderType": "selection", "visualIdPresModel": vis,
                       "telemetryCommandId": "ms1"})
        r1 = await c.post(f"{base}/launch-hybrid-view-data-dialog", content=b1,
                          headers={"Content-Type": ct1})
        import re
        ds = re.search(r'"datasource":"(federated\.[a-z0-9]+)"', r1.text)
        cn = re.search(r'"connectionName":"([a-z]+\.[a-z0-9]+)"', r1.text)
        datasource = ds.group(1) if ds else ""
        conn = cn.group(1) if cn else ""

        b2, ct2 = _mp({"dataProviderType": "selection", "viewDataTableId": "",
                       "isSummaryTable": "true", "datasource": datasource,
                       "connectionName": conn, "sqlQuery": "", "tableName": "",
                       "visualIdPresModel": vis, "topN": str(top_n),
                       "telemetryCommandId": "ms2"})
        r2 = await c.post(f"{base}/get-view-data-dialog-tab-pres-model", content=b2,
                          headers={"Content-Type": ct2})
        if len(r2.text) < 3000:
            return {"error": "no data returned (marks may need selection)",
                    "worksheet": worksheet, "status": r2.status_code}

    result = _reconstruct_view_data(r2.text)
    result["worksheet"] = worksheet
    result["note"] = ("Underlying data via vizql view-data commands — pure HTTP, no UI. "
                      f"{result['page_rows']} rows on this page; "
                      f"{result.get('total_dictionary_values')} unique values in dictionary.")
    return result


class TableauSession:
    """
    A live vizql session for a viz — established once via the browser (guest
    auth), then driven entirely over HTTP. Set parameters/filters and pull the
    underlying data via the vizql commands, no UI clicking.
    """

    def __init__(self, cap: dict, worksheet: str, dashboard: str = ""):
        import re
        import httpx
        cfg = cap.get("config") or {}
        self.sid = cfg.get("sessionid")
        self.vroot = cfg.get("vizql_root")
        self.host = cap["host"]
        self.bootstrap = cap.get("bootstrap", "")
        self.worksheet = worksheet
        self.dashboard = dashboard or worksheet
        self.base = f"{self.host}{self.vroot}/sessions/{self.sid}/commands/tabdoc"
        # data source ids (needed by view-data); pull from bootstrap
        ds = re.search(r"(federated\.[a-z0-9]+)", self.bootstrap)
        # the physical connection is NOT the federated id — match the real driver
        cn = re.search(r"((?:sqlserver|sqlproxy|excel|textscan|hyper|snowflake|postgres|redshift|bigquery)\.[a-z0-9]+)",
                       self.bootstrap)
        self.datasource = ds.group(1) if ds else ""
        self.connection = cn.group(1) if cn else ""
        self.client = httpx.Client(cookies=cap["cookies"],
                                   timeout=httpx.Timeout(300.0, connect=30.0),
                                   follow_redirects=True,
                                   headers={"User-Agent": "Mozilla/5.0", "Accept": "text/javascript"})
        self._n = 0

    def _cid(self):
        self._n += 1
        return f"ms{self._n}"

    def _post(self, command: str, fields: dict) -> str:
        body, ct = _mp({**fields, "telemetryCommandId": self._cid()})
        r = self.client.post(f"{self.base}/{command}", content=body,
                             headers={"Content-Type": ct})
        return r.text

    def set_parameter(self, global_field_name: str, value: str) -> str:
        """
        Set a parameter by its LITERAL value string (globalFieldName + valueString —
        the form tableauscraper uses; the idx form does NOT apply). The command is
        synchronous: the response carries the freshly re-rendered model, so we
        return it for the caller to read the new data straight out of it.
        """
        return self._post("set-parameter-value", {
            "globalFieldName": global_field_name,
            "valueString": value,
            "useUsLocale": "false",
        })

    def set_filter_by_values(self, qualified_field_caption: str, values: list,
                             exclude: bool = False) -> str:
        """
        Dashboard-level categorical filter by literal VALUE STRINGS (robust — no
        index resolution). Returns the (synchronous) response with the new model.
        """
        import json
        return self._post("dashboard-categorical-filter", {
            "dashboard": self.dashboard,
            "qualifiedFieldCaption": qualified_field_caption,
            "exclude": "true" if exclude else "false",
            "filterUpdateType": "filter-replace",
            "filterValues": json.dumps(values),
        })

    def set_filter_by_index(self, global_field_name: str, member_indices: list,
                            delta_add: list = None, delta_remove: list = None) -> str:
        """Worksheet categorical filter by member index (position in the filter's domain)."""
        import json
        fields = {
            "visualIdPresModel": json.dumps({"worksheet": self.worksheet,
                                             "dashboard": self.dashboard}),
            "globalFieldName": global_field_name,
        }
        if delta_add is not None or delta_remove is not None:
            fields["filterUpdateType"] = "filter-delta"
            fields["filterAddIndices"] = json.dumps(delta_add or [])
            fields["filterRemoveIndices"] = json.dumps(delta_remove or [])
        else:
            fields["filterUpdateType"] = "filter-replace"
            fields["filterIndices"] = json.dumps(member_indices)
        return self._post("categorical-filter-by-index", fields)

    def view_data(self, top_n: int = 1000000, prefer: str = "selection") -> dict:
        """
        Pull the current view's data. `prefer='underlying'` after a parameter/
        filter change (the 'selection' provider returns the STALE default marks
        and ignores param changes; 'underlying' reflects the current filter state).
        """
        import json
        import re
        vis = json.dumps({"worksheet": self.worksheet, "dashboard": self.dashboard})
        order = (("underlying", "false"), ("selection", "true")) if prefer == "underlying" \
            else (("selection", "true"), ("underlying", "false"))
        for dpt, summ in order:
            launch = self._post("launch-hybrid-view-data-dialog",
                                {"dataProviderType": dpt, "visualIdPresModel": vis})
            # datasource + connectionName come from the launch response
            ds = re.search(r'"datasource":"(federated\.[a-z0-9]+)"', launch) \
                or re.search(r'(federated\.[a-z0-9]+)', launch)
            cn = re.search(r'((?:sqlserver|sqlproxy|excel|textscan|hyper|snowflake|postgres|redshift|bigquery|mysql|oracle|athena|databricks)\.[a-z0-9]+)', launch)
            datasource = ds.group(1) if ds else self.datasource
            connection = cn.group(1) if cn else self.connection
            txt = self._post("get-view-data-dialog-tab-pres-model", {
                "dataProviderType": dpt, "viewDataTableId": "", "isSummaryTable": summ,
                "datasource": datasource, "connectionName": connection,
                "sqlQuery": "", "tableName": "", "visualIdPresModel": vis,
                "topN": str(top_n)})
            if len(txt) > 3000:
                out = _reconstruct_view_data(txt)
                out["provider"] = dpt
                return out
        return {"rows": [], "page_rows": 0, "provider": None,
                "note": "no data (both providers empty)"}

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass


def _parse_bootstrap_chunks(raw: str) -> list:
    """Parse the length-prefixed dual-JSON of a bootstrap/command response."""
    import json
    import re
    out, i = [], 0
    while i < len(raw):
        m = re.match(r"(\d+);", raw[i:])
        if not m:
            break
        ln = int(m.group(1))
        st = i + m.end()
        try:
            out.append(json.loads(raw[st:st + ln]))
        except Exception:
            pass
        i = st + ln
    return out


def discover_model(cap: dict) -> dict:
    """
    Auto-discover a viz's scrapable structure from the bootstrap — works on ANY
    Tableau viz, no hardcoding. Returns:
      { dashboard, worksheets, parameters:[{name,caption,values}],
        filters:[{caption, field, worksheet}], datasource }
    """
    raw = cap.get("bootstrap", "")
    cfg = cap.get("config") or {}
    chunks = _parse_bootstrap_chunks(raw)

    model = {"dashboard": "", "worksheets": [], "parameters": [], "filters": [],
             "datasource": ""}

    # dashboard / active sheet
    model["dashboard"] = (cfg.get("current_sheet_name")
                          or _deep_get(cap, "sheetName")
                          or next((_deep_get(c, "sheetName") for c in chunks
                                   if _deep_get(c, "sheetName")), ""))
    # datasource id
    import re
    ds = re.search(r"(federated\.[a-z0-9]+)", raw)
    model["datasource"] = ds.group(1) if ds else ""

    seen_ws, seen_param, seen_filt = set(), set(), set()

    def walk(o):
        if isinstance(o, dict):
            # worksheet names
            wn = o.get("worksheet")
            if isinstance(wn, str) and wn and wn not in seen_ws:
                seen_ws.add(wn)
                model["worksheets"].append(wn)
            # parameter controls
            if "parameterControl" in o or (o.get("fieldCaption") and isinstance(o.get("formattedValues"), list)):
                pc = o.get("parameterControl", o)
                name = pc.get("parameterName", "")
                cap_ = pc.get("fieldCaption", "")
                vals = pc.get("formattedValues", [])
                key = name or cap_
                if key and key not in seen_param and isinstance(vals, list):
                    seen_param.add(key)
                    model["parameters"].append({"name": name, "caption": cap_,
                                                "values": vals[:500]})
            # categorical filters
            for fk in ("categoricalFilter", "quickFilter", "categoricalFilterField"):
                if fk in o and isinstance(o[fk], dict):
                    f = o[fk]
                    cap2 = f.get("fieldCaption") or f.get("caption") or ""
                    fld = f.get("globalFieldName") or f.get("fn") or ""
                    key = cap2 or fld
                    if key and key not in seen_filt:
                        seen_filt.add(key)
                        model["filters"].append({"caption": cap2, "field": fld,
                                                 "worksheet": f.get("worksheet", "")})
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    for c in chunks:
        walk(c)
    # If filter captions didn't surface cleanly, derive filterable fields from the
    # data-source columns (the [none:Field:nk] identifiers) — works on any viz.
    if not any(f.get("caption") for f in model["filters"]):
        cols = sorted(set(re.findall(r"\[none:([A-Za-z0-9 _]+):[a-z]+\]", raw)))
        # drop obvious measures/ids; keep dimension-like columns
        cols = [c for c in cols if not c.lower().endswith(("id", "latitude", "longitude"))]
        model["filters"] = [{"caption": c, "field": f"[{model['datasource']}].[none:{c}:nk]",
                             "worksheet": ""} for c in cols]
    return model


async def discover(url: str) -> dict:
    """Establish the session and return the viz's scrapable structure (no data pull)."""
    cap = await _establish(url)
    m = discover_model(cap)
    m["url"] = url
    m["worksheets"] = m["worksheets"][:30]
    return m


def parameter_values(cap: dict, caption: str = "State") -> dict:
    """Read a parameter's name + full ordered value list from the bootstrap."""
    import json
    import re
    raw = cap.get("bootstrap", "")
    hits = {}
    def walk(o):
        if isinstance(o, dict):
            if o.get("fieldCaption") == caption and isinstance(o.get("formattedValues"), list):
                hits["name"] = o.get("parameterName", "")
                hits["values"] = o["formattedValues"]
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o[:5]:
                walk(v)
    # parse length-prefixed chunks
    i = 0
    while i < len(raw):
        m = re.match(r"(\d+);", raw[i:])
        if not m:
            break
        ln = int(m.group(1))
        st = i + m.end()
        try:
            walk(json.loads(raw[st:st + ln]))
        except Exception:
            pass
        i = st + ln
    return hits


def _filter_domain_size(response_text: str, field_token: str) -> int:
    """Best-effort count of a categorical filter's domain from a render response."""
    import re
    # count members in the filter whose globalFieldName contains field_token
    m = re.search(r'none:%s:nk[^}]*?"count":(\d+)' % re.escape(field_token), response_text)
    if m:
        return int(m.group(1))
    return 0


PAGE_CAP = 1000  # rows per view-data page; a partition returning this many is truncated


def _autodetect(cap, worksheet, dashboard):
    """Fill in worksheet/dashboard from the discovered model when not supplied."""
    if worksheet and dashboard:
        return worksheet, dashboard
    m = discover_model(cap)
    ws = worksheet or (m["worksheets"][0] if m["worksheets"] else "")
    dash = dashboard or m["dashboard"] or ws
    return ws, dash


async def harvest_all(url: str, state: str = "", worksheet: str = "",
                      dashboard: str = "",
                      partition_fields=None,
                      set_parameters: dict = None,
                      max_partitions: int = 5000) -> dict:
    """
    Harvest the ENTIRE dataset for a state, beating the row cap with a recursive,
    mutually-exclusive GEOGRAPHIC partition (County → City → Zipcode). Each level
    filters by index; because geography is non-overlapping, there is NO dedup (the
    fix for the old NAICS-prefix nightmare). A partition is subdivided only when it
    returns the page cap (i.e. is truncated). Pure HTTP.

    Returns { rows, n, partitions_used, truncated_leaves, columns }.
    """
    cap = await _establish(url)
    worksheet, dashboard = _autodetect(cap, worksheet, dashboard)
    model = discover_model(cap)
    sess = TableauSession(cap, worksheet, dashboard)
    all_rows = []
    truncated_leaves = []
    partitions = [0]

    # partition fields: use supplied, else auto-discover the categorical filters
    if partition_fields is None:
        partition_fields = tuple(f["caption"] for f in model["filters"] if f.get("caption"))[:4]
    partition_fields = tuple(partition_fields)

    def field_gfn(field: str) -> str:
        # prefer a discovered filter's exact globalFieldName; else construct it
        for f in model["filters"]:
            if f.get("caption") == field and f.get("field"):
                return f["field"]
        return f"[{sess.datasource}].[none:{field}:nk]"

    def recurse(depth: int, applied: list):
        if partitions[0] >= max_partitions:
            return
        data = sess.view_data(prefer="selection")
        rows = data.get("rows", [])
        n = data.get("page_rows", 0)
        if n < PAGE_CAP or depth >= len(partition_fields):
            # complete (under cap) OR out of partition levels → take what we have
            for r in rows:
                r["_partition"] = " > ".join(applied) if applied else state
            all_rows.extend(rows)
            if n >= PAGE_CAP:
                truncated_leaves.append(" > ".join(applied) or state)
            return
        # truncated → subdivide by the next geographic field
        field = partition_fields[depth]
        gfn = field_gfn(field)
        idx = 0
        consecutive_empty = 0
        while idx < 700 and partitions[0] < max_partitions and consecutive_empty < 6:
            sess.set_filter_by_index(gfn, [idx])
            partitions[0] += 1
            before = len(all_rows)
            recurse(depth + 1, applied + [f"{field}[{idx}]"])
            if len(all_rows) == before:
                consecutive_empty += 1     # this index selected nothing → near domain end
            else:
                consecutive_empty = 0
            idx += 1
        sess.set_filter_by_index(gfn, [])  # reset filter to All before returning up

    try:
        # apply any parameters (generic) + the state shortcut
        params = dict(set_parameters or {})
        if state:
            sp = parameter_values(cap, "State")
            if sp.get("name"):
                params.setdefault(sp["name"], state)
        for pname, pval in params.items():
            # accept either a parameter globalFieldName or a caption
            gname = pname
            if not pname.startswith("["):
                match = next((p for p in model["parameters"] if p.get("caption") == pname), None)
                gname = (match or {}).get("name") or pname
            sess.set_parameter(gname, pval)
        recurse(0, [])
        # dedupe exact-duplicate rows just in case (shouldn't be needed w/ geo partition)
        seen, uniq = set(), []
        import json as _j
        for r in all_rows:
            k = _j.dumps({x: r[x] for x in r if x != "_partition"}, sort_keys=True, default=str)
            if k not in seen:
                seen.add(k)
                uniq.append(r)
        return {"state": state, "worksheet": worksheet, "n": len(uniq),
                "rows": uniq[:2000], "partition_fields": list(partition_fields),
                "partitions_used": partitions[0],
                "truncated_leaves": truncated_leaves[:50],
                "columns": list(uniq[0].keys()) if uniq else [],
                "truncated_in_response": len(uniq) > 2000,
                "note": "Recursive mutually-exclusive partition — no dedup needed."}
    finally:
        sess.close()


async def harvest_state(url: str, state: str = "", worksheet: str = "",
                        dashboard: str = "") -> dict:
    """
    Pull the current view's underlying rows from a Tableau viz over pure HTTP.
    Auto-detects the worksheet/dashboard. If `state` is given, sets the State
    parameter first (valueString command).
    """
    cap = await _establish(url)
    worksheet, dashboard = _autodetect(cap, worksheet, dashboard)
    sess = TableauSession(cap, worksheet, dashboard)
    try:
        info = {"state": state, "worksheet": worksheet}
        if state:
            pv = parameter_values(cap, "State")
            if pv.get("name"):
                sess.set_parameter(pv["name"], state)  # synchronous re-render
                info["parameter"] = pv["name"]
        data = sess.view_data(prefer="selection")
        data.update(info)
        return data
    finally:
        sess.close()


def available() -> dict:
    out = {}
    for m in ("tableauscraper", "patchright"):
        try:
            __import__(m)
            out[m] = True
        except Exception:
            out[m] = False
    return out
