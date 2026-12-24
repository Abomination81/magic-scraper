"""Durable, verified graph of native ArcGIS related records."""

import asyncio
import json
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlencode

from filelock import FileLock, Timeout as LockTimeout

from .arcgis import MIN_ID, MAX_ID, integer
from .arcgis_access import ArcGISAssociatedAccess, collected_source
from .artifacts import atomic_write
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json, decode
from .discovery import Discovery
from .file_batch import FileStore, export_jsonl, profile_state, repaired_states
from .models import DiscoveryRequest, utcnow
from .recipes import canonical
from .related_source import open_arcgis_seeds
from .related_spec import RelatedRequest, layer_contract, related_group
from .related_validation import node_record, range_hash
from .transport import Transport
from .urls import clean


class RelatedStop(Exception):
    pass


class LargeResponse(Exception):
    pass


class RelatedJob:
    def __init__(self, request, output, *, client=None, initial_access=None):
        self.request, self.directory, self.client = request, Path(output).expanduser().absolute(), client
        self.store = self.source = self.transport = None
        self.requests = self.received = self.expanded = self.committed = 0
        self.started = self.validating = time.monotonic()
        self.reason = ""
        self.checked = set()
        self.initial_access = initial_access or {}
        self.native_source = None
        self.native_phases = {}

    def tick(self):
        if time.monotonic() - self.validating > self.request.max_validation_seconds:
            raise ValueError("Relationship checkpoint validation time bound exceeded")

    def initialize(self):
        db, req = self.store.db, self.request
        db.executescript("""
          CREATE TABLE IF NOT EXISTS layers(url TEXT PRIMARY KEY,body TEXT NOT NULL,hash TEXT NOT NULL,verified INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS nodes(layer TEXT NOT NULL,oid INTEGER NOT NULL,depth INTEGER NOT NULL,
            expanded INTEGER NOT NULL DEFAULT 0,body TEXT,hash TEXT,context TEXT,bytes INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(layer,oid));
          CREATE TABLE IF NOT EXISTS roots(oid INTEGER PRIMARY KEY,body TEXT NOT NULL,hash TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS scans(id TEXT PRIMARY KEY,layer TEXT NOT NULL,oid INTEGER NOT NULL,rid INTEGER NOT NULL,
            target TEXT NOT NULL,phase TEXT NOT NULL DEFAULT 'initial',expected INTEGER,context TEXT,
            FOREIGN KEY(layer,oid) REFERENCES nodes(layer,oid), UNIQUE(layer,oid,rid));
          CREATE TABLE IF NOT EXISTS ranges(scan TEXT NOT NULL REFERENCES scans(id),phase TEXT NOT NULL,
            lo INTEGER NOT NULL,hi INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
            count INTEGER,hash TEXT,
            PRIMARY KEY(scan,phase,lo,hi));
          CREATE TABLE IF NOT EXISTS edges(scan TEXT NOT NULL REFERENCES scans(id),target_layer TEXT NOT NULL,
            target_oid INTEGER NOT NULL,hash TEXT NOT NULL,verified INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY(target_layer,target_oid) REFERENCES nodes(layer,oid),PRIMARY KEY(scan,target_oid));
          CREATE INDEX IF NOT EXISTS nodes_frontier ON nodes(expanded,depth,layer,oid);
          CREATE INDEX IF NOT EXISTS edges_target ON edges(target_layer,target_oid);
        """)
        identity, revision, access, policy = profile_state(req, with_policy=True)
        contract = {
            "codec": 1,
            "source": self.snapshot,
            "layer": self.layer,
            "depth": req.depth,
            "profile": identity,
        }
        if self.native_source:
            contract.update(
                native_source=self.native_source.model_dump(), token_transport=req.token_transport
            )
        if req.capture_attachment_metadata:
            contract["capture_attachment_metadata"] = True
        previous = self.store.get("contract")
        if previous is not None and previous != contract:
            raise ValueError("Relationship source, depth or access identity changed; use a new directory")
        with db:
            if previous is None:
                if self.snapshot["rows"] > req.max_nodes:
                    raise ValueError("Seed nodes exceed max_nodes")
                for oid, key in self.source.db.execute(
                    "SELECT oid,record_key FROM arcgis_ids WHERE phase='initial' ORDER BY oid"
                ):
                    raw = self.source.db.execute("SELECT body FROM records WHERE key=?", (key,)).fetchone()[0]
                    db.execute("INSERT INTO roots VALUES (?,?,?)", (oid, raw, digest(raw)))
                    db.execute("INSERT INTO nodes(layer,oid,depth) VALUES (?,?,0)", (self.layer, oid))
                self.store.set("contract", contract)
                self.store.set("phase", "traverse")
            states = self.store.get("access", {})
            if previous is None or revision != self.store.get("profile_revision"):
                states = {**states, **access}
            states = {**states, **self.initial_access}
            if policy != "scoped" and (
                req.retry_failed or previous and revision != self.store.get("profile_revision")
            ):
                states = repaired_states(states)
            self.store.set("access", states)
            self.store.set("profile_revision", revision)
        self.validate()

    def validate(self):
        from .related_validation import validate_graph

        self.storage = validate_graph(self.store.db, self.store.get("contract"), self.request, self.tick)
        expected = iter(
            self.source.db.execute(
                "SELECT i.oid,r.body FROM arcgis_ids i JOIN records r ON r.key=i.record_key WHERE i.phase='initial' ORDER BY i.oid"
            )
        )
        for oid, raw, hashed in self.store.db.execute("SELECT oid,body,hash FROM roots ORDER BY oid"):
            self.tick()
            if next(expected, None) != (oid, raw) or digest(raw) != hashed:
                raise ValueError("Relationship seed records changed")
        if next(expected, None) is not None:
            raise ValueError("Relationship seed inventory incomplete")

    async def start_transport(self):
        if self.transport:
            return
        req = self.request
        policy = DiscoveryRequest(
            url=self.layer,
            **{
                k: getattr(req, k)
                for k in (
                    "access_profile",
                    "profiles_dir",
                    "allowed_hosts",
                    "allow_private",
                    "respect_robots",
                    "delay",
                )
            },
            timeout=min(req.timeout, 60),
            max_requests=min(req.max_requests, 5000),
            max_response_bytes=req.max_response_bytes,
            max_total_bytes=min(req.max_total_bytes, 200_000_000),
        )
        policy.max_requests = req.max_requests
        policy.max_total_bytes = req.max_total_bytes
        self.transport = Transport(policy, client=self.client)
        if self.native_source:
            try:
                native = self.transport.native = ArcGISAssociatedAccess(
                    self.transport.profile, self.native_source, "related", req.token_transport
                )
                # Rebuild only graph-reachable advertisements from the validated checkpoint.
                queue, seen = [self.layer], set()
                while queue:
                    layer = queue.pop()
                    if layer in seen:
                        continue
                    seen.add(layer)
                    row = self.store.db.execute("SELECT body FROM layers WHERE url=?", (layer,)).fetchone()
                    if row:
                        native.advertise(layer, decode(row[0]))
                        queue.extend(native.layers - seen)
            except BaseException:
                t, self.transport = self.transport, None
                await t.close()
                raise
        self.transport.access.states.update(self.store.get("access", {}))
        self.robots = Discovery(policy, transport=self.transport)

    async def fetch(self, url, *, split=False):
        await self.start_transport()
        t = self.transport
        remaining = self.request.max_seconds - (time.monotonic() - self.started)
        if (
            remaining < 0.1
            or t.requests >= self.request.max_requests
            or t.bytes >= self.request.max_total_bytes
        ):
            raise RelatedStop("request_byte_or_time_budget_exhausted")
        if blocked := t.access_gate(url):
            raise RelatedStop("fetch:" + blocked)
        async with asyncio.timeout(remaining):
            if not await self.robots.robots_allowed(url):
                raise RelatedStop("robots_disallow_or_unavailable")
            observation = await t.get(url, refresh=True)
        if observation.status_code in (498, 499):
            t.access.observe(url, "authentication_required", operation=t.operation_key(url))
            raise RelatedStop("fetch:authentication_required")
        if observation.truncated and split and observation.status_code == 200:
            raise LargeResponse()
        if observation.state != "accessible" or observation.truncated:
            raise RelatedStop("fetch:" + observation.state)
        if observation.redirects:
            raise RelatedStop("related_endpoint_redirect_requires_new_source")
        data = decode(observation.body)
        if not isinstance(data, dict) or "error" in data:
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict) and error.get("code") in (498, 499):
                t.access.observe(url, "authentication_required", operation=t.operation_key(url))
                raise RelatedStop("fetch:authentication_required")
            raise RelatedStop("arcgis_error_or_nonobject_response")
        return data

    def changed(self, reason):
        with self.store.db:
            self.store.set("phase", "source_changed")
            self.store.set("change_reason", reason)
        raise RelatedStop(reason + "; use a new output directory")

    async def metadata(self, url, *, force=False):
        old = self.store.db.execute("SELECT body,hash FROM layers WHERE url=?", (url,)).fetchone()
        if url in self.checked and not force:
            return decode(old[0])
        await self.start_transport()
        endpoint = self.transport.native.metadata(url) if self.transport.native else url + "?f=json"
        data = await self.fetch(endpoint)
        if (
            isinstance(data.get("relationships"), list)
            and len(data["relationships"]) > self.request.max_relations_per_layer
        ):
            raise RelatedStop("relationship_inventory_budget_exhausted")
        spec = layer_contract(
            data, self.request.max_relations_per_layer, attachments=self.request.capture_attachment_metadata
        )
        if url == self.layer:
            schema = {
                "oid": spec["oid"],
                "fields": spec["fields"],
                "geometryType": spec["geometryType"],
                "spatialReference": spec["spatialReference"],
            }
            if (
                digest(canonical(schema)) != self.seed_spec["schema_hash"]
                or spec["edit_marker"] != self.seed_spec["edit_marker"]
            ):
                self.changed("seed_layer_metadata_changed")
        raw = bounded_json(spec, self.request.max_response_bytes)
        if old is not None and old != (raw, digest(raw)):
            self.changed("relationship_layer_metadata_changed")
        with self.store.db:
            if old is None:
                if (
                    self.store.db.execute("SELECT count(*) FROM layers").fetchone()[0]
                    >= self.request.max_layers
                ):
                    raise RelatedStop("layer_budget_exhausted")
                self.store.db.execute(
                    "INSERT INTO layers(url,body,hash) VALUES (?,?,?)", (url, raw, digest(raw))
                )
        self.checked.add(url)
        if self.transport.native:
            self.transport.native.advertise(url, spec)
        return spec

    def query(self, layer, oid, rid, target, lo=MIN_ID, hi=MAX_ID, *, count=False):
        params = {
            "f": "json",
            "objectIds": oid,
            "relationshipId": rid,
            "outFields": "*",
            "returnGeometry": "true",
            "returnZ": "true",
            "returnM": "true",
        }
        if (lo, hi) != (MIN_ID, MAX_ID):
            params["definitionExpression"] = f"{target['oid']} >= {lo} AND {target['oid']} <= {hi}"
        if count:
            params.update(returnCountOnly="true", outFields=target["oid"], returnGeometry="false")
        if target.get("datesInUnknownTimezone"):
            params["timeReferenceUnknownClient"] = "true"
        url = layer + "/queryRelatedRecords?" + urlencode(params)
        if self.transport and self.transport.native:
            self.transport.native.related(
                url,
                lambda parent, value: bool(
                    self.store.db.execute(
                        "SELECT 1 FROM nodes WHERE layer=? AND oid=?", (parent, value)
                    ).fetchone()
                ),
            )
        return url

    async def count(self, layer, oid, rid, target):
        data = await self.fetch(self.query(layer, oid, rid, target, count=True))
        if data.get("exceededTransferLimit"):
            raise RelatedStop("related_count_truncated")
        return related_group(data, oid, count=True)

    def split_range(self, sid, phase, lo, hi, values):
        if lo == hi:
            raise RelatedStop("related_single_record_exceeds_response_bound_or_server_truncates")
        pivots = sorted(oid for oid in values if lo <= oid < hi)
        pivot = pivots[-1] if pivots else (lo + hi) // 2
        db = self.store.db
        with db:
            if db.execute("SELECT count(*) FROM ranges").fetchone()[0] + 2 > self.request.max_ranges:
                raise RelatedStop("range_budget_exhausted")
            db.execute(
                "UPDATE ranges SET state='split' WHERE scan=? AND phase=? AND lo=? AND hi=?",
                (sid, phase, lo, hi),
            )
            db.executemany(
                "INSERT INTO ranges(scan,phase,lo,hi) VALUES (?,?,?,?)",
                [(sid, phase, lo, pivot), (sid, phase, pivot + 1, hi)],
            )

    def commit_range(self, sid, phase, lo, hi, target, depth, records, context):
        db, req = self.store.db, self.request
        storage = dict(self.storage)
        with db:
            if phase == "verify":
                existing = db.execute(
                    "SELECT target_oid FROM edges WHERE scan=? AND target_oid BETWEEN ? AND ? ORDER BY target_oid",
                    (sid, lo, hi),
                )
                for oid, _ in sorted(records):
                    if next(existing, None) != (oid,):
                        raise ValueError("Related membership changed during verification")
                if next(existing, None) is not None:
                    raise ValueError("Related records missing during verification")
            scan_context = db.execute("SELECT context FROM scans WHERE id=?", (sid,)).fetchone()[0]
            ctx = canonical(context)
            if records and scan_context is not None and scan_context != ctx:
                raise ValueError("Related response geometry context changed")
            if records:
                db.execute("UPDATE scans SET context=? WHERE id=?", (ctx, sid))
            for oid, record in records:
                try:
                    raw = bounded_json(record, req.max_record_bytes)
                except ValueError as exc:
                    if "exceeds max_record_bytes" in str(exc):
                        raise RelatedStop("record_size_budget_exhausted") from exc
                    raise
                hashed = digest(raw)
                edge = db.execute(
                    "SELECT hash FROM edges WHERE scan=? AND target_oid=?", (sid, oid)
                ).fetchone()
                if phase == "verify":
                    if edge != (hashed,):
                        raise ValueError("Related membership or record changed during verification")
                    db.execute("UPDATE edges SET verified=1 WHERE scan=? AND target_oid=?", (sid, oid))
                    continue
                if edge:
                    raise ValueError("Duplicate related ID across committed ranges")
                node = db.execute(
                    "SELECT body,context,depth FROM nodes WHERE layer=? AND oid=?", (target, oid)
                ).fetchone()
                if node and node[0] is not None and node[:2] != (raw, ctx):
                    raise ValueError("Same related record changed across parent relationships")
                if node is None:
                    if storage["nodes"] >= req.max_nodes:
                        raise RelatedStop("node_budget_exhausted")
                    db.execute("INSERT INTO nodes(layer,oid,depth) VALUES (?,?,?)", (target, oid, depth))
                    storage["nodes"] += 1
                actual_depth = min(depth, node[2]) if node else depth
                try:
                    envelope = bounded_json(
                        node_record(target, oid, actual_depth, context, record), req.max_record_bytes - 1
                    )
                except ValueError as exc:
                    if "exceeds max_record_bytes" in str(exc):
                        raise RelatedStop("record_size_budget_exhausted") from exc
                    raise
                size = len(envelope.encode()) + 1
                if node is None or node[0] is None:
                    storage["record_bytes"] += size
                    storage["records"] += 1
                db.execute(
                    "UPDATE nodes SET body=?,hash=?,context=?,bytes=?,depth=min(depth,?) WHERE layer=? AND oid=?",
                    (raw, hashed, ctx, size, depth, target, oid),
                )
                if storage["edges"] >= req.max_edges:
                    raise RelatedStop("edge_budget_exhausted")
                db.execute(
                    "INSERT INTO edges(scan,target_layer,target_oid,hash) VALUES (?,?,?,?)",
                    (sid, target, oid, hashed),
                )
                storage["edges"] += 1
            if storage["record_bytes"] > req.max_output_bytes:
                raise RelatedStop("record_byte_budget_exhausted")
            sealed = range_hash(
                context if records else None,
                ((oid, digest(canonical(record))) for oid, record in sorted(records)),
            )
            db.execute(
                "UPDATE ranges SET state='done',count=?,hash=? WHERE scan=? AND phase=? AND lo=? AND hi=?",
                (len(records), sealed, sid, phase, lo, hi),
            )
        self.storage = storage
        self.committed += 1

    async def scan(self, sid, layer, oid, rid, target_url, depth):
        db = self.store.db
        origin = await self.metadata(layer)
        target = await self.metadata(target_url)
        phase, expected = db.execute("SELECT phase,expected FROM scans WHERE id=?", (sid,)).fetchone()
        if phase == "complete":
            return
        if not db.execute("SELECT 1 FROM ranges WHERE scan=?", (sid,)).fetchone():
            expected = await self.count(layer, oid, rid, target) if origin["native_counts"] else None
            with db:
                if db.execute("SELECT count(*) FROM ranges").fetchone()[0] >= self.request.max_ranges:
                    raise RelatedStop("range_budget_exhausted")
                db.execute("UPDATE scans SET expected=? WHERE id=?", (expected, sid))
                db.execute(
                    "INSERT INTO ranges(scan,phase,lo,hi) VALUES (?,'initial',?,?)", (sid, MIN_ID, MAX_ID)
                )
        while phase in ("initial", "verify"):
            while part := db.execute(
                "SELECT lo,hi FROM ranges WHERE scan=? AND phase=? AND state='pending' ORDER BY lo,hi LIMIT 1",
                (sid, phase),
            ).fetchone():
                lo, hi = part
                records = []
                try:
                    data = await self.fetch(self.query(layer, oid, rid, target, lo, hi), split=True)
                    raw_records = related_group(data, oid)
                    seen = set()
                    for record in raw_records:
                        if not isinstance(record, dict) or not isinstance(record.get("attributes"), dict):
                            raise ValueError("Malformed related record")
                        target_id = integer(record["attributes"].get(target["oid"]))
                        if target_id in seen or not lo <= target_id <= hi:
                            raise ValueError("Duplicate or out-of-range related object ID")
                        seen.add(target_id)
                        records.append((target_id, record))
                    flag = data.get("exceededTransferLimit")
                    groups = data.get("relatedRecordGroups", [])
                    group_flag = groups[0].get("exceededTransferLimit") if groups else None
                    if any(v is not None and type(v) is not bool for v in (flag, group_flag)):
                        raise ValueError("Invalid related transfer-limit marker")
                    truncated = flag is True or group_flag is True
                    if (
                        len(records) >= min(origin["maxRecordCount"], target["maxRecordCount"])
                        and lo != hi
                        and not (expected == len(records) and (lo, hi) == (MIN_ID, MAX_ID))
                    ):
                        truncated = True
                    if expected is not None and (lo, hi) == (MIN_ID, MAX_ID) and len(records) != expected:
                        truncated = True
                    if truncated:
                        self.split_range(sid, phase, lo, hi, seen)
                        continue
                except LargeResponse:
                    self.split_range(sid, phase, lo, hi, [])
                    continue
                context = {
                    k: data[k] for k in ("geometryType", "spatialReference", "hasZ", "hasM") if k in data
                }
                self.commit_range(sid, phase, lo, hi, target_url, depth, records, context)
            count = db.execute("SELECT count(*) FROM edges WHERE scan=?", (sid,)).fetchone()[0]
            if expected is not None and count != expected:
                self.changed("related_count_does_not_match_membership")
            if phase == "initial":
                with db:
                    new = db.execute(
                        "SELECT count(*) FROM ranges WHERE scan=? AND phase='initial' AND state='done'",
                        (sid,),
                    ).fetchone()[0]
                    if (
                        db.execute("SELECT count(*) FROM ranges").fetchone()[0] + new
                        > self.request.max_ranges
                    ):
                        raise RelatedStop("range_budget_exhausted")
                    db.execute("UPDATE scans SET phase='verify' WHERE id=?", (sid,))
                    db.execute(
                        "INSERT INTO ranges(scan,phase,lo,hi) SELECT scan,'verify',lo,hi FROM ranges WHERE scan=? AND phase='initial' AND state='done'",
                        (sid,),
                    )
                phase = "verify"
            else:
                if db.execute("SELECT 1 FROM edges WHERE scan=? AND verified=0 LIMIT 1", (sid,)).fetchone():
                    self.changed("related_ids_missing_during_verification")
                if expected is not None and await self.count(layer, oid, rid, target) != expected:
                    self.changed("related_count_changed_during_verification")
                with db:
                    db.execute("UPDATE scans SET phase='complete' WHERE id=?", (sid,))
                return

    async def traverse(self):
        db = self.store.db
        await self.metadata(self.layer)
        while node := db.execute(
            "SELECT layer,oid,depth FROM nodes WHERE expanded=0 AND depth<? ORDER BY depth,layer,oid LIMIT 1",
            (self.request.depth,),
        ).fetchone():
            if self.expanded >= self.request.max_nodes_per_run:
                raise RelatedStop("node_expansion_budget_exhausted")
            layer, oid, depth = node
            spec = await self.metadata(layer)
            for relation in spec["relations"]:
                rid = relation["id"]
                sid = digest(canonical([layer, oid, rid]))
                target = layer.rsplit("/", 1)[0] + "/" + str(relation["relatedTableId"])
                with db:
                    db.execute(
                        "INSERT OR IGNORE INTO scans(id,layer,oid,rid,target) VALUES (?,?,?,?,?)",
                        (sid, layer, oid, rid, target),
                    )
                await self.scan(sid, layer, oid, rid, target, depth + 1)
            with db:
                db.execute("UPDATE nodes SET expanded=1 WHERE layer=? AND oid=?", (layer, oid))
            self.expanded += 1
        with db:
            self.store.set("phase", "verify_layers")

    async def collect(self):
        self.started = time.monotonic()
        try:
            if self.store.get("phase") == "traverse":
                await self.traverse()
            if self.store.get("phase") == "verify_layers":
                for (url,) in self.store.db.execute("SELECT url FROM layers WHERE verified=0 ORDER BY url"):
                    await self.metadata(url, force=True)
                    with self.store.db:
                        self.store.db.execute("UPDATE layers SET verified=1 WHERE url=?", (url,))
                with self.store.db:
                    self.store.set("phase", "complete")
                    self.store.set("observed_at", utcnow())
            if self.store.get("phase") == "source_changed":
                self.reason = self.store.get("change_reason", "Source changed; use a new directory")
        except RelatedStop as exc:
            self.reason = str(exc)
        except TimeoutError:
            self.reason = "run_time_budget_exhausted"
        except ValueError as exc:
            if str(exc) == "Access profile expired; prepare it again":
                raise
            self.reason = str(exc)
            with self.store.db:
                self.store.set("phase", "source_changed")
                self.store.set("change_reason", self.reason)
        finally:
            if self.transport:
                t, self.transport = self.transport, None
                try:
                    await t.close()
                finally:
                    self.requests, self.received = t.requests, t.bytes
                    if t.native:
                        self.native_phases = dict(t.native.attempts)
                    with self.store.db:
                        self.store.set("access", t.access.states)
                        self.store.set("profile_revision", t.profile.data["revision"] if t.profile else None)
        self.validating = time.monotonic()
        self.validate()
        return self.report()

    def report(self):
        db = self.store.db
        from .related_validation import graph_counts

        counts = graph_counts(db, self.request.depth)
        complete = self.store.get("phase") == "complete" and not self.reason
        dataset = export_jsonl(
            self.directory / "records.jsonl",
            (
                node_record(layer, oid, depth, decode(context), decode(raw))
                for layer, oid, depth, context, raw in db.execute(
                    "SELECT layer,oid,depth,context,body FROM nodes WHERE body IS NOT NULL ORDER BY layer,oid"
                )
            ),
        )
        edges = export_jsonl(
            self.directory / "edges.jsonl",
            (
                {
                    "source_layer": layer,
                    "source_object_id": oid,
                    "relationship_id": rid,
                    "target_layer": target,
                    "target_object_id": tid,
                    "record_sha256": hashed,
                    "verified": bool(verified),
                }
                for layer, oid, rid, target, tid, hashed, verified in db.execute(
                    "SELECT s.layer,s.oid,s.rid,e.target_layer,e.target_oid,e.hash,e.verified FROM edges e JOIN scans s ON s.id=e.scan ORDER BY s.layer,s.oid,s.rid,e.target_oid"
                )
            ),
        )
        seeds = export_jsonl(
            self.directory / "seeds.jsonl",
            (
                {"layer": self.layer, "object_id": oid, "record": decode(raw)}
                for oid, raw in db.execute("SELECT oid,body FROM roots ORDER BY oid")
            ),
        )
        layers = export_jsonl(
            self.directory / "layers.jsonl",
            (
                {"url": url, "metadata": decode(raw), "sha256": hashed, "verified": bool(verified)}
                for url, raw, hashed, verified in db.execute(
                    "SELECT url,body,hash,verified FROM layers ORDER BY url"
                )
            ),
        )
        frontier = export_jsonl(
            self.directory / "frontier.jsonl",
            (
                {
                    "layer": layer,
                    "object_id": oid,
                    "depth": depth,
                    "state": "depth_boundary" if depth >= self.request.depth else "pending",
                }
                for layer, oid, depth in db.execute(
                    "SELECT layer,oid,depth FROM nodes WHERE expanded=0 ORDER BY depth,layer,oid"
                )
            ),
        )
        scans = export_jsonl(
            self.directory / "scans.jsonl",
            (
                {
                    "id": sid,
                    "layer": layer,
                    "object_id": oid,
                    "relationship_id": rid,
                    "target": target,
                    "phase": phase,
                    "expected_count": expected,
                }
                for sid, layer, oid, rid, target, phase, expected in db.execute(
                    "SELECT id,layer,oid,rid,target,phase,expected FROM scans ORDER BY layer,oid,rid"
                )
            ),
        )
        report = {
            "schema_version": 1,
            "status": "complete"
            if complete
            else self.store.get("phase")
            if self.store.get("phase") == "source_changed"
            else "partial",
            "accepted": complete,
            "phase": self.store.get("phase"),
            "reason": self.reason,
            "depth": self.request.depth,
            "coverage": "declared_arcgis_relationships_within_requested_depth_from_selected_seed_ids",
            "snapshot_consistency": "records_and_memberships_rechecked; metadata_rechecked; not_an_atomic_remote_snapshot",
            "count_evidence": "native_counts_for_all_scans"
            if counts["scans"] == counts["scans_with_native_count"]
            else "some_scans_use_cap_bounded_partitions_without_independent_counts",
            "source": self.snapshot,
            "observed_at": self.store.get("observed_at"),
            "updated_at": utcnow(),
            **counts,
            "nodes_expanded_this_run": self.expanded,
            "ranges_committed_this_run": self.committed,
            "requests_this_run": self.requests,
            "response_bytes_this_run": self.received,
            "artifacts": {
                "dataset": dataset,
                "edges": edges,
                "seeds": seeds,
                "layers": layers,
                "frontier": frontier,
                "scans": scans,
                "checkpoint": str(self.directory / "relations.sqlite3"),
            },
            "access": {"origin_states": self.store.get("access", {})},
            **(
                {
                    "native_access": {
                        "source_binding": self.native_source.source_binding,
                        "phase_requests": self.native_phases,
                    }
                }
                if self.native_source
                else {}
            ),
        }
        no_symlink(self.directory / "report.json")
        atomic_write(self.directory / "report.json", json.dumps(clean(report), indent=2))
        with db:
            self.store.set("report", clean(report))
        return clean(report)

    async def run(self):
        no_symlink(self.directory)
        source_path = Path(self.request.source_dir).expanduser().absolute()
        if self.directory == source_path or self.directory in source_path.parents:
            raise ValueError("Relationship output must not replace its source")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        no_symlink(self.directory / "relations.lock")
        with ExitStack() as stack:
            try:
                stack.enter_context(FileLock(self.directory / "relations.lock", timeout=0))
                self.source, self.snapshot, self.seed_spec, self.layer = open_arcgis_seeds(
                    self.request, stack
                )
                self.native_source = collected_source(self.source, self.request)
            except LockTimeout:
                return {
                    "status": "busy",
                    "accepted": False,
                    "reason": "Source or relationship graph is in use",
                }
            if not (self.directory / "relations.sqlite3").exists() and any(
                p.name != "relations.lock" for p in self.directory.iterdir()
            ):
                raise ValueError("Choose an empty relationship output directory")
            self.store = FileStore(self.directory, "relations")
            stack.callback(self.store.close)
            self.initialize()
            try:
                return await self.collect()
            except (ValueError, OSError) as exc:
                child = getattr(exc, "session_metrics", {})
                exc.session_metrics = {
                    "requests": self.requests + child.get("requests", 0),
                    "response_bytes": self.received + child.get("response_bytes", 0),
                }
                raise


async def harvest_related(request: RelatedRequest, output, *, client=None, initial_access=None):
    if request.session_repair is not None:
        from .arcgis_associated_repair import harvest_with_repair

        return await harvest_with_repair(
            RelatedJob, request, output, client=client, initial_access=initial_access
        )
    return await RelatedJob(request, output, client=client, initial_access=initial_access).run()
