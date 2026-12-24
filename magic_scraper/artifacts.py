"""Complete JSON artifacts and a standalone, filterable site map."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from .urls import clean


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".writing-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_bundle(report: dict, directory: Path) -> dict[str, str | dict]:
    directory = directory.resolve()
    report = clean(report)
    pieces = {
        "report.json": report,
        "site-graph.json": report["graph"],
        "api-catalog.json": report["api_catalog"],
        "coverage-report.json": {
            k: report[k] for k in ("status", "coverage", "deferred", "warnings", "metrics")
        },
    }
    if "candidates" in report:
        pieces["recovery-decision.json"] = {
            k: report[k]
            for k in (
                "original_url",
                "selected_url",
                "resource_identity",
                "required_fields",
                "candidates",
                "searches",
            )
        }
    paths = {}
    if report.get("openapi_catalog"):
        from .openapi_contracts import export_sources

        pieces["openapi-catalog.json"] = report["openapi_catalog"]
        paths.update(export_sources(report["graph"]["nodes"], directory))
    if report.get("event_catalog"):
        from .event_contracts import export_sources

        pieces["event-catalog.json"] = report["event_catalog"]
        paths.update(export_sources(report["graph"]["nodes"], directory))
    if report.get("api_captures"):
        path = directory / "api-captures.jsonl"
        atomic_write(path, "".join(json.dumps(c, sort_keys=True) + "\n" for c in report["api_captures"]))
        paths[path.name] = str(path)
    for name, obj in pieces.items():
        path = directory / name
        atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False))
        paths[name] = str(path)
    graph = (
        json.dumps(report["graph"]).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    )
    html = MAP_HTML.replace("__GRAPH_DATA__", graph)
    atomic_write(directory / "site-map.html", html)
    paths["site-map.html"] = str(directory / "site-map.html")
    return paths


def summary(report, artifacts=None):
    return {
        "status": report["status"],
        "selected_url": report.get("selected_url"),
        "nodes": len(report["graph"]["nodes"]),
        "edges": len(report["graph"]["edges"]),
        "api_operations": len(report["api_catalog"]),
        "validated_api_operations": sum(op["state"] == "validated" for op in report["api_catalog"]),
        **(
            {
                "declared_openapi_documents": len(report["openapi_catalog"]),
                "declared_http_operations": sum(
                    e["kind"] == "operation" and e.get("role") == "http"
                    for c in report["openapi_catalog"]
                    for e in c["entities"]
                ),
                "declared_webhooks": sum(
                    e["kind"] == "webhook" for c in report["openapi_catalog"] for e in c["entities"]
                ),
                "declared_callbacks": sum(
                    e["kind"] == "callback" for c in report["openapi_catalog"] for e in c["entities"]
                ),
                "declared_response_links": sum(
                    e["kind"] == "response_link" for c in report["openapi_catalog"] for e in c["entities"]
                ),
            }
            if report.get("openapi_catalog")
            else {}
        ),
        **(
            {
                "declared_event_contracts": len(report["event_catalog"]),
                "declared_event_channels": sum(
                    e["kind"] == "channel" for c in report["event_catalog"] for e in c["entities"]
                ),
                "declared_event_operations": sum(
                    e["kind"] == "operation" for c in report["event_catalog"] for e in c["entities"]
                ),
            }
            if report.get("event_catalog")
            else {}
        ),
        "coverage": report["coverage"],
        "metrics": report["metrics"],
        "warnings": report["warnings"][:10],
        "artifacts": artifacts or {},
    }


MAP_HTML = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Magic Scraper — Site map</title><style>
body{font:15px system-ui,sans-serif;color:#e8edf2;background:#101923;margin:0}header{padding:24px 32px;border-bottom:1px solid #34414f}h1{margin:0 0 8px;font-size:25px}p{color:#b1bfce}input,select{padding:10px;border:1px solid #526478;border-radius:6px;background:#1c2938;color:#fff;margin:8px 8px 0 0}main{display:grid;grid-template-columns:minmax(350px,1fr) minmax(300px,450px);height:75vh}#list{overflow:auto;padding:12px 24px}button{display:block;text-align:left;width:100%;padding:12px;background:#192737;border:1px solid #34414f;color:#e8edf2;cursor:pointer;margin:8px 0;border-radius:6px;overflow-wrap:anywhere}button:hover{border-color:#6edcb5}small{display:block;color:#a8bdcf;margin-top:5px}aside{border-left:1px solid #34414f;padding:24px;overflow:auto;overflow-wrap:anywhere}a{color:#77dcbc}pre{white-space:pre-wrap;font-size:12px}svg{width:100%;height:180px}#counts{color:#77dcbc}@media(max-width:800px){main{display:block;height:auto}aside{border:0}}</style>
<header><h1>Magic Scraper · Site map</h1><p>Discovered resources and evidence. This map does not claim whole-site or record completeness.</p><div id="counts"></div><input id="filter" aria-label="Filter resources" placeholder="Filter by URL, title or type"><select id="kind" aria-label="Resource type"><option value="">All resource types</option></select><select id="state" aria-label="Evidence state"><option value="">All evidence states</option><option>candidate</option><option>observed</option><option>validated</option></select></header>
<main><section id="list"></section><aside id="detail">Select a resource to inspect its connections and evidence.</aside></main>
<script type="application/json" id="graph">__GRAPH_DATA__</script><script>
const graph=JSON.parse(document.getElementById('graph').textContent), byId=new Map(graph.nodes.map(n=>[n.id,n]));
const list=document.getElementById('list'), detail=document.getElementById('detail'), filter=document.getElementById('filter'), kind=document.getElementById('kind'), state=document.getElementById('state');
for(const k of [...new Set(graph.nodes.map(n=>n.kind))].sort()){const o=document.createElement('option');o.textContent=k;kind.append(o)}
document.getElementById('counts').textContent=`${graph.nodes.length} resources · ${graph.edges.length} connections · ${graph.evidence.length} evidence items`;
function show(n){detail.replaceChildren();const h=document.createElement('h2');h.textContent=n.label||n.kind;detail.append(h);const a=document.createElement('a');a.textContent=n.url;if(/^https?:/.test(n.url)){a.href=n.url;a.target='_blank';a.rel='noopener noreferrer'}detail.append(a);const p=document.createElement('pre');p.textContent=JSON.stringify(n.attributes,null,2);detail.append(p);const edges=graph.edges.filter(e=>e.source===n.id||e.target===n.id);const heading=document.createElement('h3');heading.textContent='Connections';detail.append(heading);for(const e of edges){const target=byId.get(e.source===n.id?e.target:e.source);if(!target)continue;const b=document.createElement('button');b.textContent=`${e.source===n.id?'→':'←'} ${e.relation}: ${target.label||target.url}`;b.onclick=()=>show(target);detail.append(b)}const proofs=document.createElement('pre');proofs.textContent=JSON.stringify(graph.evidence.filter(e=>n.evidence_ids.includes(e.id)),null,2);detail.append(proofs)}
function render(){const q=filter.value.toLowerCase();list.replaceChildren();const found=graph.nodes.filter(n=>(!kind.value||n.kind===kind.value)&&(!state.value||n.state===state.value)&&`${n.label} ${n.url} ${n.kind}`.toLowerCase().includes(q));for(const n of found.slice(0,1000)){const b=document.createElement('button');b.textContent=n.label||n.url;const s=document.createElement('small');s.textContent=`${n.kind} · ${n.state} · ${n.url}`;b.append(s);b.onclick=()=>show(n);list.append(b)}if(found.length>1000){const p=document.createElement('p');p.textContent='Showing 1,000 matches. Narrow the filter; the JSON contains the complete graph.';list.append(p)}}
filter.oninput=render;kind.onchange=render;state.onchange=render;render();</script></html>"""
