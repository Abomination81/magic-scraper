"""Recover broken links from observed publisher paths, without URL guessing."""

import re

from .discovery import Discovery
from .graph import SiteGraph
from .batch_spec import digest
from .models import ApiOperation, Edge, Evidence, Node, RecoveryRequest
from .recovery import evaluate_candidate, publisher_domain
from .recipes import canonical
from .urls import resource_identity, safe_url


def tokens(title):
    return sorted(set(re.findall(r"[a-z0-9]{3,}", title.lower())))


def recover(frontier):
    store, db = frontier.store, frontier.store.db
    # Rebuilt from authoritative entries. Temporary indexes keep candidate lookup on disk.
    db.executescript("""
      DROP TABLE IF EXISTS temp.recovery_candidates;
      DROP TABLE IF EXISTS temp.recovery_words;
      DROP TABLE IF EXISTS temp.recovery_edges;
      DROP TABLE IF EXISTS temp.recovery_graph;
      CREATE TEMP TABLE recovery_candidates(id TEXT PRIMARY KEY,identity TEXT,url TEXT);
      CREATE INDEX temp.recovery_identity ON recovery_candidates(identity);
      CREATE INDEX temp.recovery_urls ON recovery_candidates(url);
      CREATE TEMP TABLE recovery_words(word TEXT,id TEXT,PRIMARY KEY(word,id));
      CREATE TEMP TABLE recovery_edges(source TEXT,target TEXT,PRIMARY KEY(source,target));
      CREATE INDEX temp.recovery_targets ON recovery_edges(target);
      CREATE TEMP TABLE recovery_graph(source TEXT,target TEXT,relation TEXT,key TEXT);
      CREATE INDEX temp.recovery_graph_sources ON recovery_graph(source);
    """)
    roots = set()
    with db:
        for edge in store.rows("edge"):
            if edge["relation"] in {"embeds", "redirects_to", "calls_api", "references_api", "loads_asset"}:
                db.execute(
                    "INSERT INTO recovery_graph VALUES(?,?,?,?)",
                    (
                        edge["source"],
                        edge["target"],
                        edge["relation"],
                        canonical([edge["source"], edge["target"], edge["relation"]]),
                    ),
                )
        for assoc in store.rows("association"):
            if assoc["parent"]:
                db.execute(
                    "INSERT OR IGNORE INTO recovery_edges VALUES(?,?)", (assoc["parent"], assoc["target"])
                )
            elif assoc["source"].get("kind") == "explicit_seed":
                roots.add(assoc["target"])
        for task in store.rows("task"):
            if task["status"] != "done" or task["item"]["kind"] not in {"page", "frame", "data", "api"}:
                continue
            report = task.get("report") or {}
            obs = next(
                (
                    o
                    for o in report.get("observations", [])
                    if o["requested_url"] == safe_url(task["item"]["url"]) and o["state"] == "accessible"
                ),
                None,
            )
            if not obs:
                continue
            url = obs["url"]
            ident = resource_identity(url)
            title = report.get("page_titles", {}).get(url, "")
            db.execute(
                "INSERT INTO recovery_candidates VALUES(?,?,?)",
                (task["id"], canonical(ident) if ident else "", url),
            )
            for word in tokens(title):
                db.execute("INSERT OR IGNORE INTO recovery_words VALUES(?,?)", (word, task["id"]))

    def ancestry(key):
        rows = db.execute(
            """WITH RECURSIVE ancestors(id) AS (
            SELECT ? UNION SELECT e.source FROM recovery_edges e JOIN ancestors a ON e.target=a.id
        ) SELECT id FROM ancestors""",
            (key,),
        )
        return {k for (k,) in rows if k in roots}

    # Exhausted source generations may be revisited when new immutable imports are appended.
    keys = [
        key
        for (key,) in db.execute(
            "SELECT key FROM entries WHERE kind='task' AND status IN ('failed','recovered')"
        )
    ]
    for key in keys:
        task = store.read("task", key)
        if task["status"] == "recovered":
            task.update(status="failed", reason="not_found")
            task.pop("replacement", None)
        if task["reason"] not in {"not_found", "soft_404"}:
            continue
        item, identities = task["item"], resource_identity(task["item"]["url"])
        titles = task.get("titles", [])
        title = titles[0] if len(titles) == 1 else ""
        candidates = []
        if identities:
            candidates = [
                row[0]
                for row in db.execute(
                    "SELECT id FROM recovery_candidates WHERE identity=? ORDER BY id LIMIT 31",
                    (canonical(identities),),
                )
            ]
        elif title:
            words = tokens(title)
            if words:
                placeholders = ",".join("?" for _ in words)
                candidates = [
                    row[0]
                    for row in db.execute(
                        f"SELECT id FROM recovery_words WHERE word IN ({placeholders}) GROUP BY id ORDER BY count(*) DESC,id LIMIT 31",
                        words,
                    )
                ]
        result = {
            "resource": key,
            "original_url": item["url"],
            "state": "unresolved",
            "selected_url": None,
            "candidates": [],
            "reason": "no_observed_identity_match" if identities or title else "no_unique_identity_or_title",
        }
        original_roots = ancestry(key)
        if len(candidates) > 30:
            result["reason"] = "candidate_limit"
        else:
            for candidate_id in candidates:
                other = store.read("task", candidate_id)
                report, target = other["report"], other["item"]["url"]
                r = RecoveryRequest(
                    url=item["url"], title=title, required_fields=item["required_fields"], search=False
                )
                d = Discovery(r, transport=frontier.transport)
                d.graph.nodes = {n["id"]: Node.model_validate(n) for n in report["graph"]["nodes"]}
                d.graph.edges = {
                    (e["source"], e["target"], e["relation"]): Edge.model_validate(e)
                    for e in report["graph"]["edges"]
                }
                d.graph.evidence = {e["id"]: Evidence.model_validate(e) for e in report["graph"]["evidence"]}
                d.catalog.operations = {
                    op["id"]: ApiOperation.model_validate(op) for op in report["api_catalog"]
                }
                d.observations, d.page_titles = report["observations"], report["page_titles"]
                d.page_fields = {url: set(fields) for url, fields in report["page_fields"].items()}
                # Merge only the candidate's embedding/API chain, not unrelated site records.
                todo = [
                    n.id
                    for n in d.graph.nodes.values()
                    if n.url == safe_url(target) and n.kind in {"page", "frame", "data", "api"}
                ]
                seen = set()
                chain_limited = False
                while todo:
                    if len(seen) >= 1000:
                        chain_limited = True
                        break
                    node_id = todo.pop()
                    if node_id in seen:
                        continue
                    seen.add(node_id)
                    node = store.read("node", node_id)
                    if not node:
                        continue
                    d.graph.nodes[node_id] = Node.model_validate(node)
                    operation = store.read("api", node["attributes"].get("operation_id", ""))
                    if operation:
                        d.catalog.operations[operation["id"]] = ApiOperation.model_validate(operation)
                    for (observed_id,) in db.execute(
                        "SELECT id FROM recovery_candidates WHERE url=?", (node["url"],)
                    ):
                        fields = store.read("task", observed_id)["report"]["page_fields"]
                        for url, names in fields.items():
                            d.page_fields.setdefault(url, set()).update(names)
                    for child, relation, edge_key in db.execute(
                        "SELECT target,relation,key FROM recovery_graph WHERE source=?", (node_id,)
                    ):
                        edge = store.read("edge", edge_key)
                        d.graph.edges[(node_id, child, relation)] = Edge.model_validate(edge)
                        child_node = store.read("node", child)
                        d.graph.nodes[child] = Node.model_validate(child_node)
                        if child not in seen:
                            todo.append(child)
                same_publisher = publisher_domain(item["url"]) == publisher_domain(target)
                shared_roots = original_roots & ancestry(candidate_id)
                assessed = evaluate_candidate(
                    d, r, target, same_publisher or bool(shared_roots), "durable_frontier"
                )
                if chain_limited:
                    assessed["accepted"] = False
                    assessed["reasons"].append("candidate_evidence_chain_limit")
                # An off-publisher redirect needs the same observed publisher path too.
                if (
                    publisher_domain(assessed["effective_url"]) != publisher_domain(item["url"])
                    and not shared_roots
                ):
                    assessed["accepted"] = False
                    assessed["reasons"].append("effective_publisher_relationship_unverified")
                assessed.update(resource=candidate_id, shared_publisher_seeds=sorted(shared_roots))
                result["candidates"].append(assessed)
            accepted = {c["effective_url"]: c for c in result["candidates"] if c["accepted"]}
            if len(accepted) == 1:
                selected, candidate = next(iter(accepted.items()))
                result.update(
                    state="recovered", selected_url=selected, reason="observed_identity_and_publisher_match"
                )
                task.update(status="recovered", replacement=candidate["resource"], reason="")
            elif len(accepted) > 1:
                result["reason"] = "ambiguous_observed_replacements"
        with store.transaction():
            store.put("recovery", key, result)
            store.put("task", key, task)
            graph = SiteGraph()
            proof = graph.proof(item["url"], "frontier_recovery", key, content_hash=digest(canonical(result)))
            original = graph.node("page", item["url"], evidence=proof, frontier_resource=key)
            decision = graph.node(
                "recovery",
                item["url"],
                key="frontier-recovery:" + key,
                state="observed",
                evidence=proof,
                outcome=result["state"],
                selected_url=result["selected_url"],
                reason=result["reason"],
            )
            graph.link(original, decision, "has_recovery_decision", proof)
            for candidate in result["candidates"]:
                target = graph.node(
                    "page", candidate["url"], evidence=proof, frontier_resource=candidate["resource"]
                )
                graph.link(decision, target, "considered_replacement", proof)
            store.merge({"graph": graph.export(), "api_catalog": []})
