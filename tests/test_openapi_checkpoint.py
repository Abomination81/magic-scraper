"""Resealed checkpoints still need declarations consistent with retained source."""

import json
import sqlite3

import pytest

from magic_scraper.explore import explore
from magic_scraper.frontier import crawl_resources
from magic_scraper.frontier_spec import FrontierRequest
from test_openapi_integration import browser_policy, site as site_fixture


@pytest.fixture
def site():
    yield from site_fixture.__wrapped__()


@pytest.mark.parametrize("damage", ["projection", "child"])
async def test_resealed_frontier_damage_fails_before_network(site, tmp_path, monkeypatch, damage):
    from magic_scraper.frontier_store import FrontierStore

    base, hits, _ = site
    req = FrontierRequest(
        url=base,
        allow_private=True,
        respect_robots=False,
        delay=0,
        recover_links=False,
        conventional_documents=False,
    )
    await crawl_resources(req, tmp_path)
    store = FrontierStore(tmp_path, req)
    try:
        kind = "openapi_contract" if damage == "projection" else "openapi_operation"
        node = next(row for row in store.rows("node") if row["kind"] == kind)
        if damage == "projection":
            node["attributes"]["openapi_contract"]["entities"][0]["address"] = "invented"
        else:
            node["attributes"]["declaration"]["address"] = "invented"
        with store.transaction():
            store.put("node", node["id"], node)
    finally:
        store.close()
    before = dict(hits)

    async def forbidden(*args, **kwargs):
        raise AssertionError("Corrupt declarations must fail before HTTP")

    monkeypatch.setattr("magic_scraper.transport.Transport.get", forbidden)
    with pytest.raises(ValueError, match="OpenAPI"):
        await crawl_resources(req, tmp_path)
    assert dict(hits) == before


@pytest.mark.parametrize("damage", ["source", "projection", "child"])
async def test_resealed_ui_damage_fails_before_browser(site, tmp_path, monkeypatch, damage):
    from magic_scraper.batch_spec import digest
    from magic_scraper.recipes import canonical
    from magic_scraper.ui_checkpoint import manifest

    base, hits, _ = site
    req = browser_policy(base + "/browser-yaml")
    await explore(req, tmp_path)
    with sqlite3.connect(tmp_path / "ui.sqlite3") as db:
        kind = "openapi_operation" if damage == "child" else "openapi_contract"
        key, row = next(
            (key, json.loads(raw))
            for key, raw in db.execute("SELECT key,body FROM entries WHERE kind='node'")
            if json.loads(raw)["kind"] == kind
        )
        if damage == "source":
            row["attributes"]["openapi_contract"]["source_base64"] = "e30="
        elif damage == "projection":
            row["attributes"]["openapi_contract"]["entities"][0]["address"] = "invented"
        else:
            row["attributes"]["declaration"]["address"] = "invented"
        raw = canonical(row)
        db.execute(
            "UPDATE entries SET body=?,hash=?,bytes=? WHERE kind='node' AND key=?",
            (raw, digest(raw), len(raw.encode()), key),
        )
        marks = {
            (kind, key): (hashed, size)
            for kind, key, hashed, size in db.execute("SELECT kind,key,hash,bytes FROM entries")
        }
        db.execute("UPDATE meta SET value=? WHERE key='manifest'", (canonical(manifest(marks)),))
        db.execute(
            "UPDATE meta SET value=? WHERE key='bytes'", (canonical(sum(v[1] for v in marks.values())),)
        )
    before = dict(hits)

    async def forbidden(*args):
        raise AssertionError("Corrupt declarations must fail before browser startup")

    monkeypatch.setattr("magic_scraper.browser_runtime.BrowserRuntime.__aenter__", forbidden)
    with pytest.raises(ValueError, match="OpenAPI"):
        await explore(req, tmp_path)
    assert dict(hits) == before
