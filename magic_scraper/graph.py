"""Evidence-backed graph and atomic local persistence."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from .models import Edge, Evidence, Node, utcnow
from .urls import clean, digest, safe_url

RANK = {"candidate": 0, "observed": 1, "validated": 2, "stale": -1}


class SiteGraph:
    def __init__(self):
        self.nodes: dict[str, Node] = {}
        self.edges: dict[tuple, Edge] = {}
        self.evidence: dict[str, Evidence] = {}

    def proof(self, url, method, locator="", excerpt="", content_hash="") -> str:
        key = digest("|".join((url, method, locator, content_hash, excerpt)))
        if key not in self.evidence:
            self.evidence[key] = Evidence(
                id=key,
                source_url=safe_url(url),
                method=method,
                locator=locator,
                excerpt=excerpt[:300],
                content_hash=content_hash,
            )
        return key

    def node(self, kind, url, *, label="", state="candidate", evidence="", key="", **attrs) -> str:
        identity = digest(f"{kind}|{key or url}")
        if identity not in self.nodes:
            self.nodes[identity] = Node(id=identity, kind=kind, url=safe_url(url), label=label, state=state)
        item = self.nodes[identity]
        if RANK[state] > RANK[item.state]:
            item.state = state
        if label:
            item.label = label
        item.attributes.update(clean(attrs))
        if evidence and evidence not in item.evidence_ids:
            item.evidence_ids.append(evidence)
        return identity

    def link(self, source, target, relation, evidence=""):
        assert source in self.nodes and target in self.nodes
        key = (source, target, relation)
        if key not in self.edges:
            self.edges[key] = Edge(source=source, target=target, relation=relation)
        if evidence and evidence not in self.edges[key].evidence_ids:
            self.edges[key].evidence_ids.append(evidence)

    def export(self):
        return {
            "schema_version": 1,
            "nodes": [x.model_dump() for x in self.nodes.values()],
            "edges": [x.model_dump() for x in self.edges.values()],
            "evidence": [x.model_dump() for x in self.evidence.values()],
        }


class Store:
    """V3-only local database. Schema v1 is additive and created in an empty database."""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(directory / "discovery.sqlite3", timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, report TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS aliases (identity TEXT PRIMARY KEY, url TEXT NOT NULL, verified_at TEXT NOT NULL, evidence TEXT NOT NULL)"
        )
        self.db.commit()

    def save_run(self, run_id: str, report: dict):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?, ?, ?)", (run_id, utcnow(), json.dumps(clean(report)))
            )

    def alias(self, key: str) -> dict | None:
        row = self.db.execute(
            "SELECT url, verified_at, evidence FROM aliases WHERE identity = ? LIMIT 1", (key,)
        ).fetchone()
        return {"url": row[0], "verified_at": row[1], "evidence": json.loads(row[2])} if row else None

    def save_alias(self, key: str, url: str, evidence: dict):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO aliases VALUES (?, ?, ?, ?)",
                (key, safe_url(url), utcnow(), json.dumps(clean(evidence))),
            )

    def close(self):
        self.db.close()
