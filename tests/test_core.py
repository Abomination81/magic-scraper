"""
Abom81 Scraper — core regression suite (deterministic, offline).
================================================================
Guards the tool surface against silent rot. All tests are pure/offline (no
network, no browser, no models) so they run in <1s and catch parsing bugs.

Run:  python -m pytest tests/ -q
"""

import importlib
import pytest


# ---------------------------------------------------------------------------
# 1. Every module imports, and the MCP server registers its tools
# ---------------------------------------------------------------------------
CORE_MODULES = [
    "config", "arsenal", "memory", "planner", "recon", "intel", "semantic",
    "generator", "executor", "drift", "heal", "apispec", "selectorless",
    "monitor", "replay", "solver", "documents", "pagination", "structured",
    "discovery", "resolve", "coherence", "vision", "minter", "embedded",
    "api_discovery", "tableau", "fastapi_harvest", "fastio", "filters",
    "sourcemaps", "fetch", "aspnet", "bulkdata", "autopilot", "humanize", "frontier",
    "sustain", "incremental", "learn", "util", "errors", "engines",
    "stealth", "proxies", "solvers", "twocaptcha",
    "profiles", "cookiejar", "netrotate",
    "capture", "crawl", "workqueue", "bench", "refine", "fingerprints",
    "underbelly", "vault", "proof", "cost", "session", "export", "merge",
    "bricks", "bricklib", "recipe",
]


@pytest.mark.parametrize("mod", CORE_MODULES)
def test_module_imports(mod):
    importlib.import_module(f"abom81.{mod}")


def test_mcp_tools_register():
    import asyncio
    import mcp_server
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {t.name for t in tools}
    # v4 supertool surface — one mode-based tool per intent (collapsed from 33).
    expected = {"guide", "probe_capabilities", "research", "pull", "fetch", "crawl",
                "extract", "session", "build", "prove", "maintain"}
    assert names == expected, f"surface drift: {names ^ expected}"
    # The old per-intent tools are now INTERNAL helpers (importable, not registered).
    for gone in ("harvest_auto", "smart_fetch", "stealth_fetch", "scout_url",
                 "autopilot_plan", "paginate_all", "crawl_site", "distributed_harvest",
                 "extract_tableau", "refine_records", "antibot_benchmark",
                 "reactor_status", "discover_sources", "find_soft_targets"):
        assert gone not in names, f"tool should be an internal helper, not registered: {gone}"
        assert callable(getattr(mcp_server, gone)), f"internal helper missing: {gone}"
    assert len(tools) == 11, f"expected 11 supertools, got {len(tools)}"


def test_guide_topics_complete():
    # guide must give non-empty, structured guidance for every documented topic,
    # and captcha must be reachable (documented in the antibot topic).
    import mcp_server
    for topic in ("", "antibot", "extract", "discover", "session", "prove", "workflow"):
        g = mcp_server.guide(topic)
        assert isinstance(g, dict) and g, f"empty guide for topic={topic!r}"
    assert "supertools" in mcp_server.guide("")
    assert "captcha" in str(mcp_server.guide("antibot")).lower()


def test_version_is_current():
    import abom81
    assert abom81.__version__ == "4.1.0"


# ---------------------------------------------------------------------------
# 23. Recipe / brick system — compose the toolbox like Lego
# ---------------------------------------------------------------------------
def test_brick_registry_populated():
    from abom81 import bricks
    cat = bricks.catalog()
    assert set(cat).issubset(set(bricks.CATEGORIES))
    # every axis has at least one brick; the toolbox's capabilities are registered
    for axis in ("antibot", "coverage", "extract", "finish"):
        assert cat.get(axis), f"no bricks for {axis}"
    names = set(bricks.all_bricks())
    for must in ("coverage.api_paginate", "finish.export", "finish.geo_filter",
                 "extract.selectorless", "antibot.smart"):
        assert must in names, f"missing brick {must}"
    b = bricks.get("finish.export")
    assert b.category == "finish" and b.is_available()


def test_recipe_validate():
    from abom81 import recipe
    # compound coverage → valid without fetch/extract
    good = {"id": "a", "target": {"url": "https://x/y.json"},
            "coverage": {"brick": "coverage.api_paginate"},
            "finish": [{"brick": "finish.export", "params": {"out": "x.csv"}}]}
    assert recipe.validate(good)["ok"]
    # unknown brick → error
    bad = {"target": {"url": "u"}, "coverage": {"brick": "coverage.nope"}}
    assert not recipe.validate(bad)["ok"]
    # non-compound coverage without fetch+extract → error
    loop = {"target": {"url": "u"}, "coverage": {"brick": "coverage.single"}}
    v = recipe.validate(loop)
    assert not v["ok"] and any("not compound" in e for e in v["errors"])
    # wrong category in a slot → error
    misfit = {"target": {"url": "u"},
              "coverage": {"brick": "coverage.api_paginate"},
              "finish": [{"brick": "antibot.smart"}]}
    assert not recipe.validate(misfit)["ok"]


def test_recipe_finish_bricks_offline():
    # geo_filter + dedupe run deterministically on a Context (no network)
    import asyncio
    from abom81 import bricks
    ctx = bricks.Context(rows=[
        {"name": "A", "City": "Las Vegas"}, {"name": "B", "City": "Reno"},
        {"name": "C", "City": "Henderson"}, {"name": "C", "City": "Henderson"}])
    asyncio.run(bricks.get("finish.geo_filter").fn(
        ctx, cities=["Las Vegas", "Henderson", "Enterprise"]))
    assert len(ctx.rows) == 3 and all(r["City"] != "Reno" for r in ctx.rows)
    asyncio.run(bricks.get("finish.dedupe").fn(ctx))
    assert len(ctx.rows) == 2                       # the duplicate Henderson dropped


def test_recipe_recommend_matrix():
    # the planner maps decoded characteristics → the right bricks
    from abom81 import recipe
    # Incapsula + a search form → browser session + prefix-exhaustive + form-search + grid
    r = recipe.recommend(scout={"url": "https://esos.nv.gov/x", "anti_bot": "incapsula",
                                "forms": [{"action": "y"}]},
                         geo={"county": "Clark"}, out="nv.parquet")
    assert r["antibot"]["brick"] == "antibot.camoufox_session"
    assert r["coverage"]["brick"] == "coverage.prefix_exhaustive"
    assert r["fetch"]["brick"] == "fetch.form_search" and r["extract"]["brick"] == "extract.grid"
    fin = [s["brick"] for s in r["finish"]]
    assert "finish.geo_filter" in fin and "finish.export" in fin
    assert recipe.validate({**r, "fetch": {"brick": "fetch.form_search"}})  # structurally valid
    # a JSON API → one compound coverage brick, no browser
    a = recipe.recommend(scout={"url": "https://api.x.com/v2/list.json", "anti_bot": "none"})
    assert a["antibot"]["brick"] == "antibot.none"
    assert a["coverage"]["brick"] == "coverage.api_paginate" and "fetch" not in a


def test_recipe_save_load(tmp_path, monkeypatch):
    from abom81 import recipe
    monkeypatch.setattr(recipe, "_RECIPE_DIR", tmp_path / "recipes")
    rec = {"id": "nevada_sos", "target": {"url": "https://esos.nv.gov/x"},
           "coverage": {"brick": "coverage.api_paginate"}}
    s = recipe.save_recipe(rec)
    assert s["ok"] and "nevada_sos" in recipe.list_recipes()
    assert recipe.load_recipe("nevada_sos")["target"]["url"].endswith("/x")
    assert recipe.load_recipe("missing") is None


# ---------------------------------------------------------------------------
# 21. Native export — records → csv/tsv/json/jsonl/parquet/xlsx
# ---------------------------------------------------------------------------
def test_export_formats(tmp_path):
    from abom81 import export
    recs = [{"name": "A", "age": 30, "tags": ["x", "y"]},
            {"name": "B", "city": "SF", "meta": {"k": 1}}]   # heterogeneous + nested
    avail = export.available()
    assert avail["csv"] and avail["json"] and avail["jsonl"] and avail["tsv"]

    # csv: schema union (all keys), nested JSON-encoded, missing cells blank
    r = export.export_records(recs, str(tmp_path / "d.csv"))
    assert r["ok"] and r["rows"] == 2 and r["bytes"] > 0
    head = (tmp_path / "d.csv").read_text().splitlines()
    assert head[0] == "name,age,tags,city,meta"          # union, first-seen order
    assert '"[""x"", ""y""]"' in head[1] or '[""x""' in head[1]  # nested list encoded

    # jsonl round-trips native (nested preserved)
    import json as _json
    export.export_records(recs, str(tmp_path / "d.jsonl"))
    lines = (tmp_path / "d.jsonl").read_text().splitlines()
    assert _json.loads(lines[0])["tags"] == ["x", "y"]

    # format auto-detected from extension; explicit fmt overrides
    r = export.export_records(recs, str(tmp_path / "d.dat"), fmt="tsv")
    assert r["ok"] and r["format"] == "tsv"

    # unknown format → structured config error
    bad = export.export_records(recs, str(tmp_path / "d.xyz"))
    assert bad["ok"] is False and bad["error"]["kind"] == "config"


def test_export_parquet_and_xlsx(tmp_path):
    from abom81 import export
    avail = export.available()
    recs = [{"name": "A", "age": 30}, {"name": "B", "age": 41}]
    if avail["parquet"]:
        r = export.export_records(recs, str(tmp_path / "d.parquet"))
        assert r["ok"] and r["rows"] == 2 and (tmp_path / "d.parquet").stat().st_size > 0
        import pyarrow.parquet as pq
        assert pq.read_table(tmp_path / "d.parquet").num_rows == 2
    if avail["xlsx"]:
        r = export.export_records(recs, str(tmp_path / "d.xlsx"))
        assert r["ok"] and r["rows"] == 2 and (tmp_path / "d.xlsx").stat().st_size > 0


def test_export_missing_dep_is_structured(monkeypatch, tmp_path):
    from abom81 import export
    monkeypatch.setattr(export, "available", lambda: {**{f: True for f in export.FORMATS},
                                                      "parquet": False})
    r = export.export_records([{"a": 1}], str(tmp_path / "x.parquet"))
    assert r["ok"] is False and r["error"]["kind"] == "dependency"


# ---------------------------------------------------------------------------
# 22. Multi-source lead merge — schema map, normalise, cross-source person match
# ---------------------------------------------------------------------------
def test_merge_schema_mapping():
    from abom81 import merge
    biz = merge.map_columns(["Business Name", "Business Description", "Workforce Area",
                             "Contact First Name", "Contact Last Name", "Phone Number",
                             "Telephone Number", "City", "Address"])
    assert biz["Business Name"] == "company" and biz["Contact First Name"] == "first"
    assert biz["Contact Last Name"] == "last" and biz["Phone Number"] == "phone"
    # descriptive columns must NOT be collapsed onto an identity field
    assert "Business Description" not in biz and "Workforce Area" not in biz
    vot = merge.map_columns(["VoterID", "First Name", "Last Name", "Birth Date",
                             "Residential Address 1", "Residential City", "Residential Zip", "Phone"])
    assert vot["Residential Address 1"] == "address" and vot["Residential Zip"] == "zip"
    assert vot["Birth Date"] == "birth_date" and vot["VoterID"] == "source_id"


def test_merge_cross_source_enrichment(tmp_path):
    import csv
    from abom81 import merge
    biz = tmp_path / "biz.csv"
    vot = tmp_path / "voter.csv"
    with open(biz, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Business Name", "City", "Contact First Name", "Contact Last Name", "Phone Number"])
        w.writerow(["Acme Bail", "Las Vegas", "Paul", "Caruso", "(702) 387-5438"])
        w.writerow(["No Owner LLC", "Las Vegas", "", "", ""])
    with open(vot, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["VoterID", "First Name", "Last Name", "Birth Date",
                    "Residential Address 1", "Residential City", "Residential Zip", "Phone"])
        w.writerow(["6", "PAUL", "CARUSO", "01/02/1970", "55 Home St", "LAS VEGAS", "89101", "7025550001"])
        w.writerow(["9", "JANE", "DOE", "05/06/1990", "1 Oak Dr", "LAS VEGAS", "89102", ""])
    out = tmp_path / "master.csv"
    r = merge.merge_leads([str(biz), str(vot)], primary="biz.csv", out=str(out))
    assert r["ok"] and r["n_master"] == 2 and r["enriched"] == 1
    assert r["primary"] == "biz.csv"
    assert r["export"]["ok"] and r["export"]["rows"] == 2
    # phone normalised to digits; owner enriched with home address + DOB + personal phone
    rows = list(csv.DictReader(open(out)))
    paul = next(x for x in rows if x["company"] == "Acme Bail")
    assert paul["phone"] == "7023875438" and paul["matched"] == "True"
    assert paul["enriched_home_address"] == "55 Home St" and paul["enriched_phone"] == "7025550001"
    assert paul["enriched_birth_date"] == "01/02/1970"
    # the ownerless business is kept but not matched
    assert next(x for x in rows if x["company"] == "No Owner LLC")["matched"] == "False"


# ---------------------------------------------------------------------------
# 17. Anti-bot reactor — proxy builders, solvers off-by-default, ladder tier
# ---------------------------------------------------------------------------
def test_reactor_proxy_builders(monkeypatch):
    from abom81 import proxies
    # unconfigured → direct (None), nothing routes
    monkeypatch.delenv("ABOM81_PROXY_PROVIDER", raising=False)
    import importlib
    importlib.reload(proxies)
    assert proxies.configured() is False
    assert proxies.get_proxy() is None
    # oxylabs mobile url encodes customer/geo/sticky correctly
    monkeypatch.setenv("ABOM81_PROXY_PROVIDER", "oxylabs")
    monkeypatch.setenv("ABOM81_PROXY_USERNAME", "acme")
    monkeypatch.setenv("ABOM81_PROXY_PASSWORD", "pw")
    importlib.reload(proxies)
    url = proxies.build_proxy_url(session="s1", country="us", kind="mobile")
    assert url and "mobile.oxylabs.io" in url and "cc-us" in url and "sessid-s1" in url
    importlib.reload(proxies)  # reset module state after test


def test_reactor_solvers_off_by_default(monkeypatch):
    # with keys cleared, nothing is configured and calls fail closed (no spend)
    monkeypatch.delenv("ABOM81_CAPSOLVER_KEY", raising=False)
    monkeypatch.delenv("ABOM81_2CAPTCHA_KEY", raising=False)
    from abom81 import solvers
    monkeypatch.setattr(solvers.settings, "solvers", {})
    assert solvers.available() == {"capsolver": False, "twocaptcha": False}
    r = solvers.solve_datadome("https://x.com")
    assert r["ok"] is False and r["error"]["kind"] == "config"
    assert set(solvers.SOLVERS) >= {"turnstile", "datadome", "akamai", "kasada", "recaptcha_v2"}


def test_reactor_ladder_and_guidance():
    from abom81 import engines, fetch
    assert engines.TIERS == ("httpx", "curl_cffi", "rnet", "scrapling", "camoufox")
    ci = engines.TIERS.index
    assert fetch._min_tier_for("akamai") == ci("rnet")        # rnet has the Akamai H2 order
    assert fetch._min_tier_for("datadome") == ci("camoufox")  # real browser
    assert fetch._min_tier_for("kasada") == ci("camoufox")
    assert fetch._min_tier_for("cloudflare") == ci("curl_cffi")
    g = fetch._blocked_guidance("datadome")
    assert g["solver_for"] == "datadome"
    assert "proxy" in g["next"].lower()  # honest: IP is the top lever


def test_mouse_trajectory_replay(tmp_path, monkeypatch):
    from abom81 import humanize
    import json
    monkeypatch.setattr(humanize, "_TRAJ_BANK", [])
    fx = [[{"x": 10, "y": 10, "t": 0}, {"x": 40, "y": 5, "t": 0.1},
           {"x": 80, "y": 30, "t": 0.25}, {"x": 120, "y": 60, "t": 0.4}],
          [[0, 0, 0], [20, 40, 0.08], [60, 55, 0.2], [100, 50, 0.33]]]
    p = tmp_path / "traj.json"
    p.write_text(json.dumps(fx))
    assert humanize.load_trajectories(str(p)) == 2
    path = humanize.mouse_path((200, 200), (500, 350), seed=1)
    # replayed real path fits the vector: lands exactly on the target
    assert abs(path[-1]["x"] - 500) < 1 and abs(path[-1]["y"] - 350) < 1
    # real=False forces the synthetic Bézier path (lands on target, many points)
    syn = humanize.mouse_path((0, 0), (100, 100), seed=2, real=False)
    assert syn[-1]["x"] == 100 and syn[-1]["y"] == 100 and len(syn) > 10


def test_mouse_trajectory_autoload(tmp_path, monkeypatch):
    # Exercise checkout-local data without shipping user recordings.
    from abom81 import humanize
    monkeypatch.delenv("ABOM81_MOUSE_TRAJECTORIES", raising=False)
    monkeypatch.setattr(humanize, "__file__", str(tmp_path / "humanize.py"))
    monkeypatch.setattr(humanize, "_TRAJ_BANK", [])
    monkeypatch.setattr(humanize, "_AUTOLOAD_TRIED", False)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "trajectories.json").write_text(
        "[[[0,0,0], [20,40,0.08], [60,55,0.2], [100,50,0.33]]]"
    )
    humanize.mouse_path((10, 10), (200, 200), seed=1)  # triggers autoload
    assert humanize.trajectory_bank_size() == 1


def test_solver_reports_image_tier():
    from abom81 import solver
    a = solver.available()
    assert "recaptcha_image" in a and "recaptcha_audio" in a
    # prompt→class mapping covers the reCAPTCHA vocabulary
    assert solver._PROMPT_TO_CLASS["fire hydrants"] == "Hydrant"
    assert solver._PROMPT_TO_CLASS["traffic lights"] == "Traffic Light"


def test_vision_reports_vlm_tier():
    from abom81 import vision
    a = vision.available()
    assert "ocr_cluster" in a and "vlm" in a
    assert isinstance(a["vlm"], bool)


def test_underbelly_candidates():
    from abom81 import underbelly
    cands = underbelly._candidates("https://www.example.com/section/page")
    urls = [c["url"] for c in cands]
    kinds = {c["kind"] for c in cands}
    assert any("api.example.com" in u for u in urls)          # api subdomain probed
    assert any("m.example.com" in u for u in urls)            # mobile subdomain
    assert any("/wp-json" in u for u in urls)                 # CMS API
    assert any(u.endswith(".json") for u in urls)             # .json append
    assert {"api_subdomain", "amp", "feed"} <= kinds
    # classification: JSON body → data; challenge markers → blocked
    assert underbelly._classify(200, '[{"a":1},{"a":2}]', "application/json")["kind"] == "data"
    assert underbelly._classify(403, "Just a moment...", "text/html")["kind"] == "blocked"


def test_vault_persist(tmp_path, monkeypatch):
    from abom81 import vault
    monkeypatch.setattr(vault, "_DIR", tmp_path / "vault")
    vault.save_state("https://sub.site.example/p",
                     {"cookies": [{"name": "t", "value": "1", "domain": ".site.example", "path": "/"}],
                      "origins": [{"origin": "https://site.example", "localStorage": [{"name": "k", "value": "v"}]}]})
    st = vault.load_state("https://site.example/other")        # same registered domain
    assert st and st["origins"][0]["localStorage"][0]["value"] == "v"
    assert vault.stats()["domains"] == 1


def test_behavior_scroll_plan():
    from abom81 import humanize
    plan = humanize.scroll_plan(page_height=4000, seed=1)
    assert len(plan) > 5
    assert any(s["dy"] == 0 and s["dwell"] > 0.3 for s in plan)   # reading dwells
    assert len({s["dy"] for s in plan if s["dy"] > 0}) > 3        # variable velocity


def test_sec_fetch_headers():
    from abom81 import profiles
    chrome = profiles.get("chrome131_win").headers(navigation=True)
    assert chrome.get("Sec-Fetch-Mode") == "navigate" and chrome.get("Sec-Fetch-Dest") == "document"
    assert chrome.get("Upgrade-Insecure-Requests") == "1"
    safari = profiles.get("safari17_mac").headers(navigation=True)
    assert "Sec-Fetch-Mode" not in safari                        # Safari doesn't send them
    # a referer flips Sec-Fetch-Site to cross-site
    assert profiles.get("chrome131_win").headers(referer="https://g.com/")["Sec-Fetch-Site"] == "cross-site"


def test_refine_pipeline():
    from abom81 import refine
    recs = [{"name": "A", "amt": "1200", "when": "2024-01-15", "on": "true"},
            {"name": "A", "amt": "1200", "when": "2024-01-15", "on": "true"},  # exact dup
            {"name": "B", "amt": "9", "when": "01/20/2024", "on": "no", "extra": "x"}]
    r = refine.refine(recs, dedupe_keys=["name"], fuzzy=False)
    assert r["ok"] and r["duplicates_removed"] == 1 and r["n_out"] == 2
    assert r["schema"]["amt"] == "int" and r["schema"]["when"] == "date" and r["schema"]["on"] == "bool"
    assert r["records"][0]["amt"] == 1200 and r["records"][0]["on"] is True
    assert r["records"][0]["extra"] is None                 # schema unioned
    assert 0 <= r["quality"]["overall_completeness"] <= 1


def test_crawl_helpers():
    from abom81 import crawl
    html = ('<a href="/a">x</a><a href="https://other.com/b">y</a>'
            '<a href="mailto:z@x.com">m</a><a href="page2#frag">p</a>')
    links = crawl._links(html, "https://site.example/dir/")
    assert "https://site.example/a" in links          # relative resolved
    assert "https://other.com/b" in links             # absolute kept (scoping is separate)
    assert not any("mailto" in u for u in links)       # skipped


def test_capture_ranking_helpers():
    from abom81 import capture
    assert capture._looks_like_data("https://x.com/api/users", "application/json")
    assert capture._looks_like_data("https://x.com/data.json", "")
    assert not capture._looks_like_data("https://x.com/app.js", "application/javascript")


def test_capture_assemble_includes_pending_request():
    # a POST whose response never completed (huge/slow query) must still be captured
    # with its replayable post_body (the form-driven capture case).
    import asyncio
    from abom81 import capture
    reqs = [{"url": "https://x.gov/api/GetRows", "method": "POST",
             "post_data": "areaType=01&areas=000048&NaicsLevel=4",
             "content_type": "application/x-www-form-urlencoded"}]
    out = asyncio.run(capture._assemble([], reqs))   # no responses, one fired request
    row = out["POST https://x.gov/api/GetRows"]
    assert row["response_pending"] is True
    assert row["post_body"] == "areaType=01&areas=000048&NaicsLevel=4"
    # a request with no body is not recorded (nothing to replay)
    assert capture._on_request_collector  # collector exists
    empty = asyncio.run(capture._assemble([], [{"url": "https://x/api/z", "method": "GET",
                                                "post_data": None}]))
    assert empty == {}


def test_fingerprint_bank_coherent():
    from abom81 import fingerprints
    fp = fingerprints.sample(seed=1)
    assert fp["user_agent"] and fp["navigator_platform"] and fp["webgl_renderer"]
    st = fingerprints.stats()
    assert st["coherent"] >= 1 and st["coherent"] <= st["bank_size"]


def test_workqueue_lifecycle(tmp_path):
    from abom81 import workqueue as wq
    db = tmp_path / "q.db"
    wq.reset(db)
    assert wq.enqueue(["https://a.example/1", "https://a.example/2",
                       "https://a.example/1"], db_path=db)  # dup ignored
    s = wq.stats(db)
    assert s["by_status"].get("pending") == 2


def test_profiles_coherent():
    from abom81 import profiles
    p = profiles.pick(seed="x")
    h = p.headers()
    # a Chrome profile ships matching Client Hints; Firefox/Safari omit them
    if "chrome" in p.curl_impersonate:
        assert "sec-ch-ua" in h and "131" in h["User-Agent"]
    else:
        assert "sec-ch-ua" not in h
    # cookie-replay picks the matching browser family
    assert "firefox" in profiles.match_ua("... Firefox/133.0").curl_impersonate
    assert "chrome" in profiles.match_ua("... Chrome/131 ...").curl_impersonate


def test_cookie_handoff():
    from abom81 import cookiejar
    cookiejar.clear()
    cookiejar.store("https://a.shop.example.com/x",
                    {"cf_clearance": "TOK", "sessionthing": "z"}, "UA/Firefox")
    rec = cookiejar.get("https://a.shop.example.com/other")   # same registered domain
    assert rec and rec["cookies"].get("cf_clearance") == "TOK"
    assert "sessionthing" not in rec["cookies"]               # non-clearance dropped
    assert rec["ua"] == "UA/Firefox"
    assert cookiejar.get("https://unrelated.example.org") is None


def test_ipv6_rotation_gated(monkeypatch):
    from abom81 import netrotate
    netrotate._STATE.update({"checked": False, "enabled": False, "prefix": None})
    monkeypatch.delenv("ABOM81_IPV6_ROTATE", raising=False)
    assert netrotate.source_address() is None       # off by default → direct
    assert netrotate.status()["config_enabled"] is False


def test_fetch_recipe_persistence(tmp_path, monkeypatch):
    from abom81 import fetch
    monkeypatch.setattr(fetch, "_RECIPE_FILE", tmp_path / "recipes.json")
    fetch._save_recipe("example.gov", 2)
    assert (tmp_path / "recipes.json").exists()
    fetch._DOMAIN_TIER.clear()
    fetch._load_recipes()
    assert fetch._DOMAIN_TIER.get("example.gov") == 2


def test_twocaptcha_module_networkfree(monkeypatch):
    from abom81 import twocaptcha
    # proxy url needs an account-specific gateway host → None until configured
    monkeypatch.delenv("ABOM81_2CAPTCHA_PROXY_HOST", raising=False)
    assert twocaptcha.proxy_url() is None
    # unconfigured key → structured config error, no network
    monkeypatch.setattr(twocaptcha, "key", lambda: "")
    assert twocaptcha.configured() is False
    assert twocaptcha.balance()["error"]["kind"] == "config"
    assert twocaptcha.fingerprint()["error"]["kind"] == "config"
    assert twocaptcha.browser_connection()["error"]["kind"] == "config"


# ---------------------------------------------------------------------------
# 18. Proof corpus — schema + deterministic dry routing (the war scoreboard)
# ---------------------------------------------------------------------------
def test_proof_corpus_schema_and_routing():
    from abom81 import proof
    vc = proof.validate_corpus()
    assert vc["ok"], vc["errors"]
    assert vc["n"] >= 30                                   # ≥30 labeled targets
    assert set(vc["by_tier"]) == {"open", "api_hidden", "soft", "hard"}
    # every declared expected_strategy matches the deterministic (tier-aware) route
    for t in proof.targets():
        exp = t.get("expected_strategy")
        if exp:
            assert proof._dry_strategy(t["url"], t["tier"]) == exp, t["id"]
    # ip-sensitive hard targets exist (the honest-ceiling markers)
    assert any(t.get("ip_sensitive") for t in proof.targets())


def test_proof_offline_run():
    import asyncio
    from abom81 import proof
    r = asyncio.run(proof.run_corpus(mode="offline", save=False))
    assert r["ok"] and r["failed"] == 0 and r["passed"] == r["n"]
    assert r["schema_ok"]


def test_proof_smoke_subset():
    import asyncio
    from abom81 import proof
    smoke = [t for t in proof.targets() if t.get("smoke")]
    assert len(smoke) >= 5                                  # curated reliable subset exists
    assert not any(t.get("ip_sensitive") for t in smoke)   # smoke must not be IP-gated
    # smoke selection restricts the run to exactly those targets
    r = asyncio.run(proof.run_corpus(mode="offline", smoke=True, save=False))
    assert r["n"] == len(smoke)


def test_proof_history_safe(tmp_path, monkeypatch):
    from abom81 import proof
    # missing scoreboard → safe empty
    monkeypatch.setattr(proof, "_SCOREBOARD", tmp_path / "nope.jsonl")
    h = proof.history()
    assert h["ok"] and h["runs"] == [] and h["latest"] is None
    # partial/garbled last line must not raise
    sb = tmp_path / "sb.jsonl"
    sb.write_bytes(b'{"run_id":"r1","mode":"live","passed":3,"skipped":1,"failed":0,'
                   b'"by_tier":{"open":{"pass":3}},"avg_cost":{"avg_http_requests":2.0}}\n'
                   b'{"broken half line')
    monkeypatch.setattr(proof, "_SCOREBOARD", sb)
    h = proof.history()
    assert h["ok"] and h["latest"]["passed"] == 3
    assert h["latest"]["avg_cost"]["avg_http_requests"] == 2.0


# ---------------------------------------------------------------------------
# 19. Cost meter + budgets
# ---------------------------------------------------------------------------
def test_cost_meter_and_envelope():
    from abom81 import cost
    with cost.measure() as m:
        m.add_http(3)
        m.add_browser_sec(2.0)
        cost.current().add_http(1)            # ambient current() routes to m
        m.add_solver(0.005)
    env = m.envelope()
    assert env["http_requests"] == 4 and env["browser_sec"] == 2.0
    assert env["solver_calls"] == 1 and env["solver_usd"] == 0.005
    # no active measurement → current() is a safe no-op
    cost.current().add_browser_sec(999)       # must not raise


def test_cost_budget_trips(monkeypatch):
    from abom81 import cost
    monkeypatch.setenv("ABOM81_MAX_BROWSER_SEC", "1.0")
    with pytest.raises(cost.BudgetExceeded) as ei:
        with cost.measure() as m:
            m.add_browser_sec(0.6)
            m.add_browser_sec(0.6)            # crosses 1.0s
    assert ei.value.as_error()["error"]["kind"] == "config"
    assert ei.value.as_error()["error"]["budget_exceeded"] is True


def test_cost_meter_threadsafe():
    # concurrent fan-out (crawl / parallel harvest) records into one meter from many
    # threads via asyncio.to_thread's context copy — increments must not be lost.
    import threading
    from abom81 import cost
    with cost.measure() as m:
        def work():
            for _ in range(1000):
                m.add_http(1)
        ts = [threading.Thread(target=work) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    assert m.http_requests == 8000


class _FakeResp:
    def __init__(self, text, ctype="application/json", status=200, url="https://x.gov/r"):
        self.text = text
        self.headers = {"content-type": ctype}
        self.status_code = status
        self.url = url


def test_cost_meters_pagination_requests(monkeypatch):
    # pagination.paginate uses its own httpx.Client — the primitive must still count
    # every page request into the ambient meter (not just the supertool wrapper).
    from abom81 import pagination, cost

    calls = {"n": 0}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None):
            calls["n"] += 1
            # first page has rows, second is empty → walk stops after 2 requests
            body = '[{"a":1},{"a":2}]' if calls["n"] == 1 else "[]"
            return _FakeResp(body)

    monkeypatch.setattr(pagination.httpx, "Client", FakeClient)
    with cost.measure() as m:
        r = pagination.paginate("https://x.gov/r.json?$offset=0", page_size=1000, max_pages=5)
    assert r["ok"] and r["n"] == 2
    assert m.http_requests == calls["n"] == 2      # every request metered


# ---------------------------------------------------------------------------
# 20. Session OS — compose vault + cookiejar + recipe + meta; browser→HTTP handoff
# ---------------------------------------------------------------------------
def test_session_compose(tmp_path, monkeypatch):
    from abom81 import session, vault, cookiejar, fetch
    monkeypatch.setattr(vault, "_DIR", tmp_path / "vault")
    monkeypatch.setattr(session, "_META_FILE", tmp_path / "meta.json")
    monkeypatch.setattr(fetch, "_RECIPE_FILE", tmp_path / "recipes.json")
    session._META.clear()
    cookiejar.clear()
    fetch._DOMAIN_TIER.clear()
    # a browser earned a clearance cookie + storage; bank it at a cheap HTTP tier
    session.save("https://shop.example.com/p1",
                 storage_state={"cookies": [{"name": "cf_clearance", "value": "TOK",
                                             "domain": ".example.com", "path": "/"}],
                                "origins": []},
                 cookies={"cf_clearance": "TOK"}, ua="UA/FF", tier=1,
                 engine="camoufox", n=500)
    g = session.get("https://shop.example.com/other")     # same registered domain
    assert g["has_clearance"] and g["trusted"]
    assert g["preferred_engine"] == "curl_cffi" and g["last_rows"] == 500
    st = session.status()
    assert st["ok"] and st["sessions"]["tracked"] == 1
    session.clear("shop.example.com")
    assert session.get("shop.example.com")["has_clearance"] is False


def test_session_backed_pagination_injects_clearance():
    # after a browser banks a clearance cookie, the HTTP harvest path must replay it
    # (cookie + coherent UA) so the pull inherits that trust.
    from abom81 import cookiejar, pagination
    cookiejar.clear()
    cookiejar.store("https://api.shop.example.com/v1", {"cf_clearance": "TOK"}, "UA/Firefox")
    h = pagination._inject_session("https://shop.example.com/list.json", {})  # same reg-domain
    assert "cf_clearance=TOK" in h["Cookie"] and h["User-Agent"] == "UA/Firefox"
    # untrusted domain gets nothing injected
    assert "Cookie" not in pagination._inject_session("https://other.org/x", {})
    cookiejar.clear()


# ---------------------------------------------------------------------------
# 15. Structured errors — the failure vocabulary
# ---------------------------------------------------------------------------
def test_errors_convention():
    from abom81 import errors
    ok = errors.ok(n=3, records=[1, 2, 3])
    assert ok["ok"] is True and ok["n"] == 3
    err = errors.error("blocked", "cf challenge", status=403)
    assert err["ok"] is False and err["error"]["kind"] == "blocked" and err["error"]["status"] == 403
    # unknown kinds normalise
    assert errors.error("bogus", "x")["error"]["kind"] == "unknown"
    # exception classification
    assert errors.classify(TimeoutError("slow"))[0] == "timeout"
    assert errors.classify(ConnectionError("dns fail"))[0] == "network"
    assert errors.classify(ValueError("bad arg"))[0] == "config"
    # HTTP status mapping
    assert errors.from_status(403)["error"]["kind"] == "blocked"
    assert errors.from_status(404)["error"]["kind"] == "not_found"
    assert errors.from_status(429)["error"]["kind"] == "rate_limited"
    assert errors.from_status(200) is None


# ---------------------------------------------------------------------------
# 16. Capability probe reports honest, structured booleans
# ---------------------------------------------------------------------------
def test_probe_capabilities_shape():
    import mcp_server
    caps = mcp_server.probe_capabilities()
    for section in ("http_engines", "browsers", "parsers", "vision_ocr",
                    "captcha_solvers", "summary"):
        assert section in caps
    assert isinstance(caps["summary"]["can_ocr_screenshots"], bool)
    assert isinstance(caps["summary"]["can_solve_recaptcha_audio"], bool)


# ---------------------------------------------------------------------------
# 2. Arsenal + escalation
# ---------------------------------------------------------------------------
def test_arsenal_recommend_stack():
    from abom81 import arsenal
    r = arsenal.recommend_stack(anti_bot="cloudflare_turnstile", captcha="turnstile")
    assert "scrapling" in r["recommended_stack"]
    assert arsenal.get_tool("byparr") and arsenal.get_tool("rnet")


# ---------------------------------------------------------------------------
# 3. Selectorless extraction (repeating structure + table)
# ---------------------------------------------------------------------------
def test_selectorless_repeat():
    from abom81 import selectorless
    html = ("<div id=l>" + "".join(
        f"<div class=item><span class=name>Business Number {i} Inc</span>"
        f"<span class=city>Springfield {i}</span></div>"
        for i in range(5)) + "</div>")
    r = selectorless.mine_records(html, examples=["Business Number 0 Inc"])
    assert r["count"] == 5
    assert set(r["records"][0].keys()) == {"name", "city"}
    # rule re-applies
    assert len(selectorless.apply_rule(html, r["rule"])) == 5


def test_selectorless_table():
    from abom81 import selectorless
    html = "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr><tr><td>3</td><td>4</td></tr></table>"
    r = selectorless.mine_records(html)
    assert r["method"] == "table" and r["count"] == 2


# ---------------------------------------------------------------------------
# 4. Embedded app-state
# ---------------------------------------------------------------------------
def test_embedded_next_data_and_apollo():
    from abom81 import embedded
    html = ('<script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"items":[{"id":1,"n":"a"},{"id":2,"n":"b"},{"id":3,"n":"c"}]}}</script>'
            '<script>window.__APOLLO_STATE__={"U:1":{"__typename":"U","id":1},"U:2":{"__typename":"U","id":2}};</script>')
    r = embedded.extract(html)
    assert r["total_records"] >= 5
    assert any(rs["count"] == 3 for rs in r["record_sets"])


def test_embedded_inertia():
    from abom81 import embedded
    html = ('<div data-page=\'{"props":{"rows":[{"a":1},{"a":2},{"a":3}]}}\'></div>')
    r = embedded.extract(html)
    assert any("rows" in rs["path"] for rs in r["record_sets"])


# ---------------------------------------------------------------------------
# 5. ASP.NET
# ---------------------------------------------------------------------------
def test_aspnet_analyze_and_id_format():
    from abom81 import aspnet
    html = ('<form><input type="hidden" name="__VIEWSTATE" value="x"/>'
            '<input type="hidden" name="__EVENTVALIDATION" value="y"/>'
            '<input type="text" name="txtEntityNumber"/>'
            '<select name="ddlPageSize"><option value="10">10</option>'
            '<option value="50">50</option><option value="100">100</option></select>'
            '<a href="javascript:__doPostBack(\'gv$Page$Next\',\'\')">n</a></form>')
    a = aspnet.analyze(html)
    assert a["is_aspnet"]
    assert "__VIEWSTATE" in a["state_fields"]
    assert a["pagesize_field"] == "ddlPageSize"
    assert "txtEntityNumber" in a["sequential_id_inputs"]
    assert "sequential_id_enumerate" in a["strategies"]

    fmt = aspnet.detect_id_format(["E0001234567", "E0000000042"])
    assert fmt["template"].format(7) == "E0000000007"


# ---------------------------------------------------------------------------
# 6. Entity resolution
# ---------------------------------------------------------------------------
def test_dedupe_and_schema_map():
    from abom81 import resolve
    recs = [{"name": "ACME Corp", "city": "SF"}, {"name": "Acme Corporation", "city": "SF"},
            {"name": "Beta LLC", "city": "LA"}]
    r = resolve.dedupe(recs, keys=["name", "city"], threshold=75)
    assert r["n_unique"] == 2
    m = resolve.map_schema(["biz_name", "mailing_city"], ["name", "city", "phone"])
    assert m["mapping"].get("biz_name") == "name"


# ---------------------------------------------------------------------------
# 7. Fingerprint coherence
# ---------------------------------------------------------------------------
def test_coherence_detects_inconsistency():
    from abom81 import coherence
    bad = {"user_agent": "... Mac OS X ... HeadlessChrome/120", "navigator_platform": "Win32",
           "webdriver": True, "cdp_stack_leak": True}
    r = coherence.lint(bad)
    assert not r["coherent"] and r["score"] < 50
    good = {"user_agent": "... Macintosh; Intel Mac OS X 10_15_7 ... Chrome/120",
            "navigator_platform": "MacIntel", "ua_ch_platform": "macOS",
            "webgl_renderer": "ANGLE (Apple, Apple M2)", "webdriver": False,
            "tls_ja4": "t13d1516", "hardware_concurrency": 8, "device_memory": 8}
    assert coherence.lint(good)["coherent"]


# ---------------------------------------------------------------------------
# 8. Frontier primitives
# ---------------------------------------------------------------------------
def test_frontier_bloom_and_shard():
    from abom81 import frontier
    bf = frontier.BloomFilter(capacity=1000)
    assert bf.add("a") is False and bf.add("a") is True
    s1 = frontier.shard_for("https://data.x.gov/1", 8)
    s2 = frontier.shard_for("https://data.x.gov/2", 8)
    assert s1 == s2  # same domain → same shard
    assert frontier.registered_domain("https://a.b.cityofnewyork.us/x") == "cityofnewyork.us"


# ---------------------------------------------------------------------------
# 9. Filters / search-form decoder
# ---------------------------------------------------------------------------
def test_filter_decoder_plan():
    from abom81 import filters
    html = ('<form action=/s method=GET>'
            '<select name=state required><option value="">-- All --</option>'
            '<option value=CA>CA</option></select>'
            '<select name=year required><option value=2024>2024</option>'
            '<option value=2023>2023</option></select></form>')
    r = filters.decode_form(html, "https://x.gov")
    assert r["primary_form"]
    assert r["harvest_plan"]["strategy"] in ("iterate_smallest_filter", "single_submit_all")


# ---------------------------------------------------------------------------
# 10. Humanize (behavioral)
# ---------------------------------------------------------------------------
def test_humanize_paths_and_typing():
    from abom81 import humanize
    p = humanize.mouse_path((0, 0), (300, 200), seed=1)
    assert len(p) > 10 and p[-1]["x"] == 300.0
    plan = humanize.type_plan("hello world", seed=3)
    assert sum(1 for s in plan if s.get("char")) >= 11


# ---------------------------------------------------------------------------
# 11. Bloom/monitor diff
# ---------------------------------------------------------------------------
def test_monitor_diff():
    from abom81 import monitor
    d = monitor.diff([{"id": 1, "s": "open"}, {"id": 2, "s": "open"}],
                     [{"id": 1, "s": "closed"}, {"id": 3, "s": "open"}], key="id")
    assert d["counts"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 0}


# ---------------------------------------------------------------------------
# 12. Universal paginator — mechanism detection (offline, mocked responses)
# ---------------------------------------------------------------------------
def test_paginate_detect():
    from abom81 import pagination

    class _R:
        def __init__(self, headers, text):
            self.headers = headers
            self.text = text

    # RFC 5988 Link header
    m = pagination.detect("https://api.x.com/repos",
                          _R({"content-type": "application/json",
                              "Link": '<https://api.x.com/repos?page=2>; rel="next"'}, "[]"))
    assert m["type"] == "link_header"
    # cursor token in JSON body
    m = pagination.detect("https://api.x.com/list",
                          _R({"content-type": "application/json"},
                             '{"data": [], "next_cursor": "abc"}'))
    assert m["type"] == "cursor" and m["cursor_key"] == "next_cursor"
    # offset param in the URL
    m = pagination.detect("https://data.x.gov/resource/a.json?$offset=0",
                          _R({"content-type": "application/json"}, "[]"))
    assert m["type"] == "offset"
    # ASP.NET postback HTML
    m = pagination.detect("https://x.gov/Grid.aspx",
                          _R({"content-type": "text/html"},
                             "<input name=__VIEWSTATE><a href=javascript:__doPostBack('g','')>2</a>"))
    assert m["type"] == "aspnet"


# ---------------------------------------------------------------------------
# 13. Incremental / diff scraping — record-level deltas + watermark
# ---------------------------------------------------------------------------
def test_incremental_deltas_and_watermark(tmp_path, monkeypatch):
    from abom81 import incremental, monitor
    name = "utest_inc_" + tmp_path.name
    # first run = baseline (full set)
    r1 = incremental.deltas(name, [{"id": 1, "s": "a"}, {"id": 2, "s": "a"}])
    assert r1["first_run"] and r1["n"] == 2
    # second run = only added + changed
    r2 = incremental.deltas(name, [{"id": 1, "s": "a"}, {"id": 2, "s": "X"}, {"id": 3, "s": "n"}])
    assert not r2["first_run"]
    assert len(r2["added"]) == 1 and len(r2["changed"]) == 1
    # watermark = max value
    incremental.set_watermark(name, "id", [{"id": 10}, {"id": 99}, {"id": 42}])
    assert incremental.get_watermark(name, "id") == 99
    # cleanup state files
    incremental._state_path(name).unlink(missing_ok=True)
    monitor._snap_path(name).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 14. Self-learning write-back — record win → recall + platform generalization
# ---------------------------------------------------------------------------
def test_learn_writeback_and_generalize(tmp_path):
    from abom81.memory import MemoryStore
    from abom81 import learn
    store = MemoryStore(tmp_path).load_sync()
    # a win on one socrata portal
    r = learn.record_win(store, "data.a.gov", "self_describing_api",
                         platform="socrata", pagination_type="api_offset", records=1000)
    assert r["recorded"] and r["generalized_to_platform"]
    # same-domain recall boosts the winning strategy
    g1 = learn.prior_guidance(store, "data.a.gov", platform="socrata")
    assert g1["boosts"].get("self_describing_api", 0) > 0
    # an UNSEEN socrata domain inherits the platform preference
    learn.record_win(store, "data.b.gov", "self_describing_api", platform="socrata", records=1000)
    g2 = learn.prior_guidance(store, "data.brandnew.gov", platform="socrata")
    assert g2["boosts"].get("self_describing_api", 0) > 0
