"""A bounded crawler that builds a site graph and discovers data interfaces."""

from __future__ import annotations

import base64
import asyncio
import json
import re
from collections import deque
from urllib.parse import urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup
from protego import Protego

from .apis import ApiCatalog, Candidate, js_candidates, openapi_candidates, record_summary
from .graph import SiteGraph
from .models import DiscoveryRequest, Observation
from .transport import Transport, report_observation
from .urls import digest, fetch_url, normalize_url, origin, resource_identity, safe_url
from .arcgis_spec import json_resource, inspect as inspect_arcgis
from .socrata_spec import inspect as inspect_socrata, inspect_html as inspect_socrata_html
from .tableau_spec import inspect_html as inspect_tableau_html

DOWNLOAD = re.compile(r"\.(pdf|csv|xlsx?|zip|tar|tgz|gzip|parquet|docx?|gz|jsonl|ndjson)(?:$|\?)", re.I)
WRITE = re.compile(r"/(logout|delete|remove|unsubscribe|purchase|checkout)(?:/|\?|$)", re.I)


def _rules_look_like_html(obs: Observation) -> bool:
    prefix = obs.body.lstrip("\ufeff \t\r\n")[:2048]
    # A comment may quote tags even when a redirect mislabels text rules as HTML.
    prefix = re.sub(r"#[^\r\n]*", "", prefix).lstrip()
    return prefix.startswith("<") or bool(re.search(r"<(?:!doctype\s+html|html|body|head)\b", prefix, re.I))


class Discovery:
    def __init__(self, request: DiscoveryRequest, *, transport: Transport | None = None):
        self.request = request
        self.transport = transport or Transport(request)
        self.owns_transport = transport is None
        self.graph = SiteGraph()
        self.catalog = ApiCatalog(self.graph, request.max_operations)
        self.captures = {}
        self.capture_incomplete = False
        self.queue = deque()
        self.queued = set()
        self.visited = set()
        self.observations = []
        self.page_fields: dict[str, set[str]] = {}
        self.page_titles: dict[str, str] = {}
        self.deferred = []
        self.robots: dict[str, Protego | None] = {}
        self.robots_locks = {}
        self.warnings = []
        self.pages = 0
        self.assets = 0
        self.raw_api_urls: dict[str, str] = {}
        self.browser_targets = [request.url]
        self.browser_visited = set()
        self.source_map_depth = 0

    def defer(self, url, reason):
        if len(self.deferred) < 5000:
            self.deferred.append({"url": safe_url(url), "reason": reason})

    def enqueue(self, url, depth=0, kind="page", parent="", relation="links_to", evidence=""):
        try:
            url = json_resource(normalize_url(url))
        except ValueError:
            return
        if len(self.graph.nodes) >= 10000:
            self.defer(url, "node_limit")
            return
        node = self.graph.node(kind, url, evidence=evidence)
        if parent:
            self.graph.link(parent, node, relation, evidence)
        if DOWNLOAD.search(fetch_url(url)):
            self.graph.nodes[node].kind = "download"
            return
        if not self.transport.in_scope(url):
            self.defer(url, "out_of_scope")
            return
        if WRITE.search(url):
            self.defer(url, "potential_write_action")
            return
        if depth > self.request.max_depth:
            self.defer(url, "depth_limit")
            return
        identity = (url, kind)
        if identity not in self.queued:
            self.queued.add(identity)
            self.queue.append((url, depth, kind))

    async def robots_allowed(self, url):
        if not self.request.respect_robots:
            return True
        lock = self.robots_locks.setdefault(origin(url), asyncio.Lock())
        async with lock:
            return await self._robots_allowed(url)

    async def _robots_allowed(self, url):
        host_origin = origin(url)
        if host_origin not in self.robots:
            robots_url = host_origin + "/robots.txt"
            obs = await self.transport.get(robots_url)
            # Transport has already followed permitted redirects. Never parse a leftover 3xx as rules.
            if obs.state == "accessible" and obs.status_code == 206:
                obs = obs.model_copy(update={"state": "truncated", "truncated": True})
            elif obs.state == "accessible" and (
                not 200 <= (obs.status_code or 0) < 300 or _rules_look_like_html(obs)
            ):
                obs = obs.model_copy(update={"state": "invalid_rules_response"})
            self.observations.append(report_observation(obs))
            if obs.status_code in (404, 410):
                self.robots[host_origin] = None
            elif obs.state == "accessible":
                parser = Protego.parse(obs.body)
                self.robots[host_origin] = parser
                for sitemap in parser.sitemaps:
                    try:
                        self.enqueue(normalize_url(sitemap, robots_url), kind="sitemap")
                    except ValueError:
                        continue
            else:
                self.defer(url, "robots_unavailable")
                return False
        parser = self.robots.get(host_origin)
        return parser is None or parser.can_fetch(url, "MagicScraper")

    def rules_failure(self, url):
        """Summarize the failed rules lookup without exposing redirect queries or paths."""
        path = origin(url) + "/robots.txt"
        for item in reversed(self.observations):
            if item.get("requested_url") != path:
                continue
            result = {k: item[k] for k in ("state", "status_code") if k in item}
            if item.get("incomplete_status_code") is not None:
                result.update(status_code=item["incomplete_status_code"], body_incomplete=True)
            if (item.get("state") == "network_error" or result.get("body_incomplete")) and re.fullmatch(
                r"(?:[A-Za-z0-9_]{1,64}Error|(?:Connect|Read|Write|Pool)Timeout)", item.get("error") or ""
            ):
                result["error"] = item["error"]
            if item.get("redirects"):
                destination = urlsplit(item["url"])
                if destination.hostname and destination.netloc != urlsplit(path).netloc:
                    result["redirect_host"] = destination.netloc
                    result["redirect_to_rules"] = destination.path == "/robots.txt"
            return result
        return {}

    def add_api(self, candidate, source, evidence, parent="", operation_name="", state="candidate"):
        op = self.catalog.add(candidate, source, evidence, operation_name=operation_name, state=state)
        if op:
            self.raw_api_urls.setdefault(op.id, candidate.url)
            node = self.graph.node("api", op.url, key=op.id, evidence=evidence)
            if parent:
                self.graph.link(
                    parent, node, "calls_api" if state == "observed" else "references_api", evidence
                )
        return op

    def inspect_js(self, source, source_url, context_url, depth, parent, content_hash=""):
        for candidate in js_candidates(source, context_url, asset_base=source_url):
            proof = self.graph.proof(
                source_url, "javascript_ast", candidate.locator, content_hash=content_hash
            )
            if candidate.kind == "api":
                self.add_api(candidate, source_url, proof, parent)
            elif candidate.kind in ("websocket", "sse"):
                node = self.graph.node(candidate.kind, candidate.url, evidence=proof)
                self.graph.link(parent, node, "references_event_interface", proof)
            elif candidate.kind in ("script", "sourcemap"):
                self.enqueue(candidate.url, depth, candidate.kind, parent, "loads_asset", proof)
                node = self.graph.nodes.get(digest(candidate.kind + "|" + candidate.url))
                if node:
                    node.attributes.setdefault("document_url", context_url)
            elif not candidate.unresolved:
                self.enqueue(candidate.url, depth + 1, "page", parent, "declares_route", proof)
        # Inline source maps are parsed as data, never executed.
        match = re.search(
            r"sourceMappingURL\s*=\s*data:application/json[^,]*;base64,([A-Za-z0-9+/=]+)", source
        )
        if match and len(match[1]) < self.request.max_response_bytes:
            try:
                self.inspect_json(
                    json.loads(base64.b64decode(match[1])),
                    source_url,
                    depth,
                    parent,
                    content_hash,
                    context_url,
                )
            except (ValueError, UnicodeDecodeError):
                self.warnings.append({"url": safe_url(source_url), "reason": "invalid_inline_source_map"})

    def inspect_json(self, data, url, depth, parent, content_hash="", context_url="", source_text=None):
        from .api_declarations import inspect as inspect_contract

        if inspect_contract(self, data, url, parent, content_hash, text=source_text):
            return
        if inspect_socrata(self, data, url, depth, parent, content_hash):
            return
        if inspect_arcgis(self, data, url, depth, parent, content_hash):
            return
        if isinstance(data, dict) and data.get("swagger") == "2.0":
            for candidate, name in openapi_candidates(data, url):
                evidence = self.graph.proof(url, "openapi", candidate.locator, content_hash=content_hash)
                self.add_api(candidate, url, evidence, parent, operation_name=name)
            for name in data.get("webhooks") or {}:
                evidence = self.graph.proof(url, "openapi", f"webhooks.{name}", content_hash=content_hash)
                node = self.graph.node(
                    "webhook",
                    url,
                    key=url + "#webhooks/" + name,
                    label=name,
                    evidence=evidence,
                    declared=True,
                )
                self.graph.link(parent, node, "declares_webhook", evidence)
            return
        if isinstance(data, dict) and data.get("version") == 3 and isinstance(data.get("sources"), list):
            if self.source_map_depth >= 3:
                self.defer(url, "source_map_depth_limit")
                return
            sources, content = data["sources"], data.get("sourcesContent") or []
            self.source_map_depth += 1
            try:
                for index, source in enumerate(content[:30]):
                    if isinstance(source, str) and len(source) <= self.request.max_response_bytes:
                        name = sources[index] if index < len(sources) else str(index)
                        self.inspect_js(
                            source, url + "#" + name, context_url or url, depth, parent, content_hash
                        )
                if len(content) > 30:
                    self.defer(url, "source_map_entry_limit")
            finally:
                self.source_map_depth -= 1
            if not content:
                self.warnings.append({"url": safe_url(url), "reason": "source_map_has_no_embedded_source"})
            return
        summary = record_summary(data)
        proof = self.graph.proof(url, "json_response", summary["row_path"], content_hash=content_hash)
        op = self.add_api(Candidate(url), url, proof, parent, state="observed")
        if op:
            self.catalog.observe(op, data, 200, proof, replay=True)
            if op.response_kind != "application_state":
                self.page_fields.setdefault(url, set()).update(op.populated_fields)

    def inspect_html(self, html, url, depth, parent, content_hash=""):
        inspect_socrata_html(self, html, url, depth, parent, content_hash)
        inspect_tableau_html(self, html, url, parent, content_hash)
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        self.page_titles[url] = title
        self.graph.nodes[parent].label = title
        fields = self.page_fields.setdefault(url, set())
        # A heading alone does not prove a populated field.
        for table in soup.find_all("table"):
            headers = [th.get_text(" ", strip=True) for th in table.select("tr th")]
            for row in table.select("tr"):
                cells = row.find_all("td", recursive=False)
                if headers and len(cells) == len(headers):
                    fields.update(name for name, cell in zip(headers, cells) if cell.get_text(strip=True))
                elif len(cells) == 2 and cells[1].get_text(strip=True):
                    fields.add(cells[0].get_text(" ", strip=True).rstrip(":"))
        for term in soup.select("dt"):
            description = term.find_next_sibling("dd")
            if description and description.get_text(strip=True):
                fields.add(term.get_text(" ", strip=True).rstrip(":"))
        if fields:
            proof = self.graph.proof(url, "populated_html_fields", "table/dl", content_hash=content_hash)
            self.graph.node("page", url, state="observed", evidence=proof, populated_fields=sorted(fields))
        base = url
        base_tag = soup.find("base", href=True)
        if base_tag:
            try:
                base = normalize_url(base_tag["href"], url)
            except ValueError:
                pass
        tags = soup.find_all(["a", "iframe", "frame", "script", "link", "form"])
        if len(tags) > 1000:
            self.defer(url, "document_link_limit")
        for index, tag in enumerate(tags[:1000]):
            locator = f"{tag.name}[{index}]"
            proof = self.graph.proof(url, "html", locator, content_hash=content_hash)
            if tag.name == "script":
                if tag.get("src"):
                    try:
                        asset = normalize_url(tag["src"], base)
                    except ValueError:
                        continue
                    self.enqueue(asset, depth, "script", parent, "loads_asset", proof)
                    # JS fetch() relative URLs resolve to the document, not the bundle.
                    asset_node = self.graph.nodes.get(digest("script|" + asset))
                    if asset_node:
                        asset_node.attributes.setdefault("document_url", base)
                elif tag.get("type") in ("application/json", "application/ld+json"):
                    try:
                        source_text = tag.string or tag.get_text()
                        data = json.loads(source_text)
                        from .api_declarations import inspect as inspect_contract

                        if inspect_contract(self, data, url, parent, text=source_text):
                            continue
                        # App bootstrap configuration is not a dataset record.
                        # Only arrays of record objects contribute populated fields.
                        summary = record_summary(data)
                        if isinstance(data, list) or (summary["row_path"] and summary["row_path"] != "$"):
                            fields.update(summary["populated_fields"])
                    except ValueError:
                        pass
                else:
                    self.inspect_js(tag.string or tag.get_text(), url, base, depth, parent, content_hash)
                continue
            if tag.name == "form":
                try:
                    target = normalize_url(tag.get("action") or url, base)
                except ValueError:
                    continue
                inputs = [
                    {"name": x.get("name", ""), "type": x.get("type", x.name)}
                    for x in tag.find_all(["input", "select", "textarea"])
                    if x.get("name")
                ]
                node = self.graph.node(
                    "form",
                    target,
                    key=url + locator,
                    label=tag.get("id", ""),
                    evidence=proof,
                    method=tag.get("method", "GET").upper(),
                    fields=inputs,
                )
                self.graph.link(parent, node, "contains_form", proof)
                continue
            ref = tag.get("src") if tag.name in ("iframe", "frame") else tag.get("href")
            if not ref or (ref.startswith("#") and not ref.startswith(("#/", "#!"))):
                continue
            try:
                target = normalize_url(ref, base)
            except ValueError:
                continue
            if tag.name == "link":
                rel = tag.get("rel", [])
                if not any(
                    x in rel
                    for x in (
                        "alternate",
                        "canonical",
                        "sitemap",
                        "modulepreload",
                        "service-desc",
                        "service-doc",
                    )
                ):
                    continue
            kind = "frame" if tag.name in ("iframe", "frame") else "page"
            if target.split("?")[0].endswith(".json"):
                kind = "data"
            if tag.name == "link" and "sitemap" in tag.get("rel", []):
                kind = "sitemap"
            if tag.name == "link" and "modulepreload" in tag.get("rel", []):
                kind = "script"
            self.enqueue(
                target,
                depth + (kind not in ("script",)),
                kind,
                parent,
                "embeds" if kind == "frame" else "links_to",
                proof,
            )

    async def drain(self):
        while self.queue:
            url, depth, kind = self.queue.popleft()
            if (url, kind) in self.visited:
                continue
            self.visited.add((url, kind))
            asset = kind in ("script", "sourcemap")
            if self.assets >= self.request.max_assets if asset else self.pages >= self.request.max_pages:
                self.defer(url, "asset_limit" if asset else "page_limit")
                continue
            if not await self.robots_allowed(url):
                # Failed lookups already deferred the URL as robots_unavailable.
                if origin(url) in self.robots:
                    self.defer(url, "robots_disallow")
                continue
            if asset:
                self.assets += 1
            else:
                self.pages += 1
            observation = await self.transport.get(url)
            self.observations.append(report_observation(observation))
            proof = self.graph.proof(observation.url, "http_get", content_hash=observation.content_hash)
            node = self.graph.node(
                kind,
                url,
                state="observed",
                evidence=proof,
                access_state=observation.state,
                status_code=observation.status_code,
            )
            if observation.url != fetch_url(url):
                final = self.graph.node("page", observation.url, evidence=proof, state="observed")
                self.graph.link(node, final, "redirects_to", proof)
            identity = resource_identity(url)
            if identity:
                resource = self.graph.node(
                    "resource",
                    url,
                    key=json.dumps(identity, sort_keys=True),
                    label="/".join(identity.values()),
                    evidence=proof,
                    identity=identity,
                )
                self.graph.link(node, resource, "identifies", proof)
            if observation.state != "accessible":
                from .openapi_links import observe_missing

                observe_missing(self, observation, depth)
                if observation.state not in ("not_found",):
                    self.defer(url, observation.state)
                continue
            body, content_type = observation.body, observation.headers.get("content-type", "")
            from .jsonl_spec import named_jsonlines
            from .api_documents import yaml_document

            is_yaml = yaml_document(observation.url, content_type)

            if not is_yaml and ("json" in content_type or kind in ("data", "api")):
                from .openapi_links import observe

                observe(
                    self,
                    observation.url,
                    "GET",
                    observation.status_code,
                    body,
                    request_headers=observation.request_header_pairs,
                    response_headers=observation.response_header_pairs,
                    depth=depth,
                )

            if named_jsonlines(observation.url.split("?", 1)[0].split("#", 1)[0], content_type):
                # A line-delimited download is not a malformed single JSON document.
                # The acquisition reader validates its physical lines and emits links.
                continue
            if kind == "script" or "javascript" in content_type:
                document = self.graph.nodes[node].attributes.get("document_url", self.request.url)
                self.inspect_js(body, observation.url, document, depth, node, observation.content_hash)
            elif ("json" in content_type or kind in ("data", "sourcemap")) and not is_yaml:
                try:
                    self.inspect_json(
                        json.loads(body),
                        observation.url,
                        depth,
                        node,
                        observation.content_hash,
                        self.graph.nodes[node].attributes.get("document_url", self.request.url),
                        source_text=body,
                    )
                except ValueError:
                    from .api_declarations import inspect_json_text

                    if not inspect_json_text(self, body, observation.url, node, observation.content_hash):
                        self.warnings.append({"url": safe_url(url), "reason": "invalid_json"})
            elif is_yaml:
                from .api_declarations import inspect_yaml

                inspect_yaml(self, body, observation.url, node, observation.content_hash)
            elif (
                kind == "sitemap"
                or content_type.lower().split(";", 1)[0].strip() in {"application/xml", "text/xml"}
                or content_type.lower().split(";", 1)[0].strip().endswith("+xml")
            ):
                try:
                    tree = ElementTree.fromstring(body)
                    locations = [n.text for n in tree.iter() if n.tag.rsplit("}", 1)[-1] == "loc" and n.text]
                    for target in locations[:1000]:
                        self.enqueue(
                            normalize_url(target, observation.url),
                            depth + 1,
                            "sitemap" if "sitemapindex" in tree.tag else "page",
                            node,
                            "lists_resource",
                            proof,
                        )
                    if len(locations) > 1000:
                        self.defer(url, "sitemap_entry_limit")
                except (ValueError, ElementTree.ParseError):
                    self.warnings.append({"url": safe_url(url), "reason": "invalid_sitemap"})
            elif "html" in content_type or "<html" in body.lower():
                self.inspect_html(body, observation.url, depth, node, observation.content_hash)

    async def run(self) -> dict:
        try:
            for url in [self.request.url, *self.request.seed_urls]:
                self.enqueue(url)
            # Conventional read-only discovery documents, all inside scope and budget.
            for path, kind in [("/sitemap.xml", "sitemap"), ("/openapi.json", "data")]:
                self.enqueue(origin(self.request.url) + path, kind=kind)
            await self.drain()
            if self.request.browser != "off":
                from .browser import capture

                for target in dict.fromkeys(self.browser_targets):
                    if target in self.browser_visited:
                        continue
                    if len(self.browser_visited) >= self.request.max_browser_pages:
                        self.defer(target, "browser_page_limit")
                        continue
                    self.browser_visited.add(target)
                    await capture(self, target)
                await self.drain()
            if self.request.probe_apis:
                attempted = set()
                while True:
                    op = next(
                        (item for item in self.catalog.operations.values() if item.id not in attempted), None
                    )
                    if op is None:
                        break
                    attempted.add(op.id)
                    if op.state == "validated" or op.method != "GET" or op.unresolved or op.effect == "write":
                        continue
                    target = self.raw_api_urls.get(op.id, op.url)
                    if DOWNLOAD.search(fetch_url(target)) and op.request_shape.get("openapi_response_links"):
                        continue
                    if not self.transport.in_scope(target) or WRITE.search(target):
                        op.reason = "Outside scope or potentially mutating operation; not probed"
                        continue
                    if not await self.robots_allowed(target):
                        op.reason = "robots.txt does not permit this probe"
                        continue
                    response = await self.transport.get(target)
                    self.observations.append(report_observation(response))
                    op.status_code = response.status_code
                    if response.state != "accessible":
                        from .openapi_links import observe_missing

                        observe_missing(
                            self,
                            response,
                            min(
                                (r["depth"] for r in op.request_shape.get("openapi_response_links", [])),
                                default=0,
                            ),
                        )
                        op.reason = response.state
                        if response.state not in ("not_found", "out_of_scope"):
                            self.defer(target, "api_probe_" + response.state)
                        continue
                    from .openapi_links import observe

                    observe(
                        self,
                        response.url,
                        "GET",
                        response.status_code,
                        response.body,
                        depth=min(
                            (r["depth"] for r in op.request_shape.get("openapi_response_links", [])),
                            default=0,
                        ),
                        request_headers=response.request_header_pairs,
                        response_headers=response.response_header_pairs,
                    )
                    from .api_documents import yaml_document
                    from .api_declarations import (
                        inspect as inspect_contract,
                        inspect_json_text,
                        inspect_yaml,
                        metadata_marker,
                    )

                    content_type = response.headers.get("content-type", "")
                    if yaml_document(response.url, content_type):
                        if not inspect_yaml(self, response.body, response.url, "", response.content_hash):
                            op.reason = "GET returned YAML without a recognized API declaration"
                            continue
                        data = metadata_marker(self, response.body, response.url)
                    else:
                        try:
                            data = json.loads(response.body)
                        except ValueError:
                            if not inspect_json_text(
                                self, response.body, response.url, "", response.content_hash
                            ):
                                op.reason = "GET returned non-JSON content"
                                continue
                            data = metadata_marker(self, response.body, response.url)
                        else:
                            inspect_contract(
                                self, data, response.url, "", response.content_hash, text=response.body
                            )
                    proof = self.graph.proof(target, "api_get_probe", content_hash=response.content_hash)
                    op.effect = "read"
                    self.catalog.observe(op, data, response.status_code, proof, replay=True)
                await self.drain()
            return self.report()
        finally:
            if self.owns_transport:
                await self.transport.close()

    def report(self):
        from .event_contracts import catalog
        from .openapi_contracts import catalog as openapi_catalog

        event_catalog = catalog(self.graph.nodes.values())
        declarations = openapi_catalog(self.graph.nodes.values())
        limitations = [
            d for d in self.deferred if d["reason"] not in ("out_of_scope", "potential_write_action")
        ]
        partial = bool(limitations or self.catalog.deferred or self.queue or self.warnings)
        usable = any(
            n.attributes.get("access_state") == "accessible" or n.attributes.get("rendered")
            for n in self.graph.nodes.values()
            if n.kind in ("page", "frame", "data")
        )
        return {
            "schema_version": 1,
            "status": ("partial" if partial else "complete") if usable else "unavailable",
            "scope": "discoverable resources within configured hosts and budgets",
            "record_completeness": "not_evaluated",
            "graph": self.graph.export(),
            "api_catalog": [op.model_dump() for op in self.catalog.operations.values()],
            **({"event_catalog": event_catalog} if event_catalog else {}),
            **({"openapi_catalog": declarations} if declarations else {}),
            **(
                {"api_captures": [self.captures[k].model_dump() for k in sorted(self.captures)]}
                if self.captures
                else {}
            ),
            "observations": self.observations,
            "deferred": self.deferred,
            "warnings": self.warnings,
            "coverage": {
                "visited_pages": self.pages,
                "visited_assets": self.assets,
                "frontier_exhausted": not partial,
                "whole_site_complete": False,
                "browser_pages": len(self.browser_visited),
                "queued_resources": len(self.queue),
                "operations_omitted_by_limit": self.catalog.deferred,
                **(
                    {"captured_requests": len(self.captures), "capture_incomplete": self.capture_incomplete}
                    if self.captures or self.capture_incomplete
                    else {}
                ),
            },
            "page_fields": {safe_url(k): sorted(v) for k, v in self.page_fields.items()},
            "page_titles": {safe_url(k): v for k, v in self.page_titles.items()},
            "metrics": self.transport.stats(),
        }


async def discover(request: DiscoveryRequest, *, transport: Transport | None = None) -> dict:
    return await Discovery(request, transport=transport).run()
