"""
Recipe — snap bricks together into a clean scrape.
==================================================
A recipe is a small declarative object: pick one brick per decision axis (plus a
list of finish bricks) and the runner threads a shared Context through them.

    {
      "id": "nevada_sos",
      "target": {"url": "https://esos.nv.gov/EntitySearch/OnlineEntitySearch"},
      "antibot":  {"brick": "antibot.smart"},
      "coverage": {"brick": "coverage.prefix_exhaustive", "params": {"depth": 3}},
      "fetch":    {"brick": "fetch.form_search", "params": {...}},
      "extract":  {"brick": "extract.grid"},
      "finish":  [{"brick": "finish.geo_filter", "params": {"county": "Clark"}},
                  {"brick": "finish.export",     "params": {"out": "nv.parquet"}}]
    }

If the coverage brick is **compound** (owns coverage→rows itself, e.g. a paginator),
`fetch`/`extract` are unused — a simple API scrape is one coverage brick + export.
Otherwise the runner loops: for each item the coverage brick yields → fetch → extract
→ accumulate. Every run carries a `cost` envelope. Deterministic. No LLM.
"""

from __future__ import annotations

import inspect

from abom81 import bricks, errors
from abom81.config import settings

_RECIPE_DIR = settings.knowledge_dir.parent / "recipes"


async def _maybe_await(v):
    return await v if inspect.isawaitable(v) else v


async def _as_coro(v):
    """Wrap a possibly-sync brick return so asyncio.wait_for can time it out."""
    return await v if inspect.isawaitable(v) else v


def validate(recipe: dict) -> dict:
    """Check a recipe references real, correctly-categorised bricks. {ok, errors}."""
    errs = []
    if not isinstance(recipe, dict):
        return errors.error("config", "recipe must be a dict")
    if not recipe.get("target", {}).get("url") and not recipe.get("coverage"):
        errs.append("recipe needs target.url or a coverage brick")
    slots = {"antibot": "antibot", "coverage": "coverage",
             "fetch": "fetch", "extract": "extract"}
    for slot, cat in slots.items():
        step = recipe.get(slot)
        if not step:
            continue
        b = bricks.get(step.get("brick", ""))
        if not b:
            errs.append(f"{slot}: unknown brick {step.get('brick')!r}")
        elif b.category != cat:
            errs.append(f"{slot}: brick {b.name} is category {b.category}, not {cat}")
    cov = recipe.get("coverage")
    if cov:
        cb = bricks.get(cov.get("brick", ""))
        if cb and not cb.produces_rows and not (recipe.get("fetch") and recipe.get("extract")):
            errs.append(f"coverage {cb.name} is not compound — recipe needs fetch + extract bricks")
    for i, step in enumerate(recipe.get("finish", []) or []):
        b = bricks.get(step.get("brick", ""))
        if not b:
            errs.append(f"finish[{i}]: unknown brick {step.get('brick')!r}")
        elif b.category != "finish":
            errs.append(f"finish[{i}]: {b.name} is not a finish brick")
    return {"ok": not errs, "errors": errs}


async def run(recipe: dict, save_scoreboard: bool = True) -> dict:
    """Execute a recipe. Returns {ok, id, n, records(sample), cost, steps, export?}."""
    v = validate(recipe)
    if not v["ok"]:
        return errors.error("config", "invalid recipe", recipe_errors=v["errors"])
    import asyncio
    from abom81 import cost
    ctx = bricks.Context(target=dict(recipe.get("target", {})))
    item_timeout = float(recipe.get("reliability", {}).get("item_timeout_sec", 0) or 0)
    max_fails = int(recipe.get("reliability", {}).get("max_consecutive_failures", 0) or 0)
    try:
        with cost.measure() as meter:
            # 1. antibot setup (may open a long-lived browser session)
            ab = recipe.get("antibot")
            if ab:
                await _run_step(ctx, ab)
            # 2. coverage
            cov = recipe["coverage"]
            covb = bricks.get(cov["brick"])
            if covb.produces_rows:
                await _run_step(ctx, cov)
            else:
                items = await _maybe_await(covb.fn(ctx, **cov.get("params", {}))) or []
                fb = bricks.get(recipe["fetch"]["brick"])
                eb = bricks.get(recipe["extract"]["brick"])
                fparams = recipe["fetch"].get("params", {})
                eparams = recipe["extract"].get("params", {})
                fails = 0
                for i, item in enumerate(items):
                    if meter.over_budget():
                        ctx.note("stopped: over budget")
                        break
                    try:
                        call = fb.fn(ctx, item=item, **fparams)
                        resp = await (asyncio.wait_for(_as_coro(call), item_timeout)
                                      if item_timeout else _maybe_await(call))
                        rows = await _maybe_await(eb.fn(ctx, response=resp, item=item, **eparams))
                        ctx.add_rows(rows)
                        fails = 0
                    except Exception as e:
                        fails += 1
                        ctx.note(f"item {item} failed ({fails}): {str(e)[:60]}")
                        if max_fails and fails >= max_fails:
                            ctx.note(f"aborting: {fails} consecutive failures")
                            break
            # 3. finish
            for step in recipe.get("finish", []) or []:
                await _run_step(ctx, step)
    except cost.BudgetExceeded as be:
        return {**be.as_error(), "id": recipe.get("id"), "n": len(ctx.rows),
                "steps": ctx.log}
    finally:
        await ctx.teardown()

    out = {"ok": True, "id": recipe.get("id"), "n": len(ctx.rows),
           "records": ctx.rows[:50], "truncated": len(ctx.rows) > 50,
           "cost": meter.envelope(), "steps": ctx.log}
    if ctx.meta.get("export"):
        out["export"] = ctx.meta["export"]
    if ctx.meta.get("quality"):
        out["quality"] = ctx.meta["quality"]
    return out


async def _run_step(ctx, step):
    b = bricks.get(step["brick"])
    if not b:
        ctx.note(f"missing brick {step.get('brick')}")
        return
    await _maybe_await(b.fn(ctx, **step.get("params", {})))


# ---------------------------------------------------------------------------
# recipe library — save/load named recipes
# ---------------------------------------------------------------------------
def save_recipe(recipe: dict) -> dict:
    rid = recipe.get("id")
    if not rid:
        return errors.error("config", "recipe needs an id to save")
    try:
        import orjson
        _RECIPE_DIR.mkdir(parents=True, exist_ok=True)
        (_RECIPE_DIR / f"{rid}.json").write_bytes(orjson.dumps(recipe, option=orjson.OPT_INDENT_2))
        return {"ok": True, "id": rid, "path": str(_RECIPE_DIR / f"{rid}.json")}
    except Exception as e:
        return errors.from_exception(e)


def load_recipe(rid: str) -> dict | None:
    p = _RECIPE_DIR / f"{rid}.json"
    if not p.exists():
        return None
    try:
        import orjson
        return orjson.loads(p.read_bytes())
    except Exception:
        return None


def list_recipes() -> list:
    if not _RECIPE_DIR.exists():
        return []
    return sorted(p.stem for p in _RECIPE_DIR.glob("*.json"))


# ---------------------------------------------------------------------------
# planner — map decoded site characteristics → a recommended recipe
# ---------------------------------------------------------------------------
_ANTIBOT_BY_PROTECTION = {
    "none": "antibot.none",
    "cloudflare": "antibot.smart", "akamai": "antibot.smart", "unknown": "antibot.smart",
    "rate_limited": "antibot.smart",
    "incapsula": "antibot.camoufox_session", "imperva": "antibot.camoufox_session",
    "datadome": "antibot.camoufox_session", "kasada": "antibot.camoufox_session",
    "perimeterx": "antibot.camoufox_session",
}


def recommend(scout: dict = None, target_url: str = "", geo: dict = None,
              out: str = "") -> dict:
    """The "it has X → I need brick Y" matrix. Given scout signals (protection,
    api endpoints, pagination, forms), assemble a recommended recipe. Selectors for
    a form-search recipe are left blank for you to fill from the decode."""
    scout = scout or {}
    from urllib.parse import urlparse
    url = target_url or scout.get("url", "")
    dom = urlparse(url if "://" in url else "https://" + url).netloc.replace("www.", "")
    prot = (scout.get("anti_bot") or scout.get("protection") or "none").lower()
    rec = {"id": dom.replace(".", "_") or "recipe", "target": {"url": url}, "finish": []}
    # antibot brick from the protection
    rec["antibot"] = {"brick": _ANTIBOT_BY_PROTECTION.get(prot, "antibot.smart")}
    # transport + coverage from the data shape
    api = scout.get("api_endpoints") or []
    pag = scout.get("pagination")
    forms = scout.get("forms") or []
    if "/resource/" in url and url.split("?")[0].endswith(".json"):
        rec["coverage"] = {"brick": "coverage.socrata"}
    elif api or pag or url.split("?")[0].endswith(".json"):
        rec["coverage"] = {"brick": "coverage.api_paginate", "params": {"max_records": 0}}
    elif forms:
        rec["coverage"] = {"brick": "coverage.prefix_exhaustive", "params": {"depth": 2}}
        rec["fetch"] = {"brick": "fetch.form_search",
                        "params": {"field_selector": "", "submit_selector": "",
                                   "result_selector": "", "pre_actions": []}}
        rec["extract"] = {"brick": "extract.grid"}
        rec["_todo"] = "fill fetch.form_search selectors from the decode; use depth:3 to beat a result cap"
    else:
        rec["coverage"] = {"brick": "coverage.crawl", "params": {"max_pages": 50}}
    # finish chain
    if geo:
        rec["finish"].append({"brick": "finish.geo_filter", "params": geo})
    rec["finish"].append({"brick": "finish.dedupe"})
    if out:
        rec["finish"].append({"brick": "finish.export", "params": {"out": out}})
    rec["_from"] = {"protection": prot, "has_forms": bool(forms), "has_api": bool(api or pag)}
    return rec
