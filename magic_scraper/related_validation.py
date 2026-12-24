"""Validate relationship graph checkpoints independently of network work."""

from functools import lru_cache

from .arcgis import MIN_ID, MAX_ID, integer
from .batch_spec import digest
from .dataset_source import bounded_json, decode
from .recipes import canonical


def node_record(layer, oid, depth, context, record):
    return {
        "_relation": {"layer": layer, "object_id": oid, "depth": depth, "geometry_context": context},
        "record": record,
    }


def range_hash(context, entries):
    import hashlib

    check = hashlib.sha256(canonical(context).encode())
    for oid, hashed in entries:
        check.update(canonical([oid, hashed]).encode())
    return check.hexdigest()


def graph_counts(db, depth):
    nodes, expanded, records, record_bytes = db.execute(
        "SELECT count(*),coalesce(sum(expanded),0),count(body),coalesce(sum(bytes),0) FROM nodes"
    ).fetchone()
    edges, verified = db.execute("SELECT count(*),coalesce(sum(verified),0) FROM edges").fetchone()
    scans, complete, counts = db.execute(
        "SELECT count(*),coalesce(sum(phase='complete'),0),count(expected) FROM scans"
    ).fetchone()
    return {
        "nodes": nodes,
        "expanded_nodes": expanded,
        "records": records,
        "record_bytes": record_bytes,
        "edges": edges,
        "verified_edges": verified,
        "scans": scans,
        "completed_scans": complete,
        "scans_with_native_count": counts,
        "layers": db.execute("SELECT count(*) FROM layers").fetchone()[0],
        "seed_nodes": db.execute("SELECT count(*) FROM roots").fetchone()[0],
        "pending_nodes": db.execute(
            "SELECT count(*) FROM nodes WHERE expanded=0 AND depth<?", (depth,)
        ).fetchone()[0],
        "depth_boundary_nodes": db.execute("SELECT count(*) FROM nodes WHERE depth>=?", (depth,)).fetchone()[
            0
        ],
    }


def validate_graph(db, contract, request, tick):
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Relationship checkpoint references corrupt")
    depth = contract["depth"]
    layers = set()
    for url, raw, hashed, verified in db.execute("SELECT url,body,hash,verified FROM layers ORDER BY url"):
        tick()
        if digest(raw) != hashed or verified not in (0, 1):
            raise ValueError("Relationship layer checkpoint corrupt")
        if contract.get("capture_attachment_metadata"):
            capabilities = decode(raw).get("attachments")
            if (
                not isinstance(capabilities, dict)
                or set(capabilities) != {"available", "query", "count", "pagination"}
                or (capabilities["available"] is not None and type(capabilities["available"]) is not bool)
                or any(type(capabilities[k]) is not bool for k in ("query", "count", "pagination"))
            ):
                raise ValueError("Relationship attachment capabilities are missing or invalid")
        layers.add(url)

    @lru_cache(maxsize=16)
    def metadata(url):
        row = db.execute("SELECT body FROM layers WHERE url=?", (url,)).fetchone()
        if row is None:
            raise ValueError("Relationship layer metadata missing")
        return decode(row[0])

    counts = graph_counts(db, depth)
    if counts["seed_nodes"] != contract["source"]["rows"]:
        raise ValueError("Relationship seed inventory count changed")
    for oid, raw, hashed in db.execute("SELECT oid,body,hash FROM roots ORDER BY oid"):
        tick()
        node = db.execute(
            "SELECT depth FROM nodes WHERE layer=? AND oid=?", (contract["layer"], oid)
        ).fetchone()
        if digest(raw) != hashed or node != (0,):
            raise ValueError("Relationship seed record/node corrupt")
    if (
        counts["nodes"] > request.max_nodes
        or counts["edges"] > request.max_edges
        or counts["layers"] > request.max_layers
        or counts["record_bytes"] > request.max_output_bytes
    ):
        raise ValueError("Existing relationship graph exceeds requested bounds")
    if db.execute("SELECT count(*) FROM ranges").fetchone()[0] > request.max_ranges:
        raise ValueError("Existing relationship ranges exceed requested bound")
    for layer, oid, node_depth, expanded, raw, hashed, ctx, size in db.execute(
        "SELECT layer,oid,depth,expanded,body,hash,context,bytes FROM nodes ORDER BY layer,oid"
    ):
        tick()
        integer(oid)
        if expanded not in (0, 1) or not 0 <= node_depth <= depth:
            raise ValueError("Relationship node state/depth corrupt")
        root = (
            layer == contract["layer"]
            and db.execute("SELECT 1 FROM roots WHERE oid=?", (oid,)).fetchone() is not None
        )
        parent_depth = db.execute(
            "SELECT min(n.depth) FROM edges e JOIN scans s ON s.id=e.scan JOIN nodes n ON n.layer=s.layer AND n.oid=s.oid WHERE e.target_layer=? AND e.target_oid=?",
            (layer, oid),
        ).fetchone()[0]
        if root and node_depth != 0 or not root and (parent_depth is None or node_depth != parent_depth + 1):
            raise ValueError("Relationship node provenance/depth corrupt")
        if raw is not None:
            data = decode(raw)
            if (
                layer not in layers
                or data.get("attributes", {}).get(metadata(layer)["oid"]) != oid
                or digest(raw) != hashed
            ):
                raise ValueError("Relationship node record/hash corrupt")
            expected = bounded_json(
                node_record(layer, oid, node_depth, decode(ctx), data), request.max_record_bytes - 1
            )
            if size != len(expected.encode()) + 1:
                raise ValueError("Relationship record byte count corrupt")
        elif not root or hashed is not None or ctx is not None or size:
            raise ValueError("Related node is missing its record")
        wanted = {r["id"] for r in metadata(layer)["relations"]} if layer in layers else set()
        actual = {r[0] for r in db.execute("SELECT rid FROM scans WHERE layer=? AND oid=?", (layer, oid))}
        if (
            not actual <= wanted
            or expanded
            and (layer not in layers or actual != wanted or node_depth >= depth)
        ):
            raise ValueError("Relationship node/scan inventory corrupt")
        if (
            expanded
            and db.execute(
                "SELECT 1 FROM scans WHERE layer=? AND oid=? AND phase!='complete' LIMIT 1", (layer, oid)
            ).fetchone()
        ):
            raise ValueError("Expanded relationship node has unfinished scans")
    for sid, layer, oid, rid, target, phase, expected, context in db.execute(
        "SELECT id,layer,oid,rid,target,phase,expected,context FROM scans ORDER BY id"
    ):
        tick()
        relation = next((r for r in metadata(layer)["relations"] if r["id"] == rid), None)
        if (
            sid != digest(canonical([layer, oid, rid]))
            or relation is None
            or target != layer.rsplit("/", 1)[0] + "/" + str(relation["relatedTableId"])
        ):
            raise ValueError("Relationship scan provenance corrupt")
        if (
            phase not in ("initial", "verify", "complete")
            or expected is not None
            and (type(expected) is not int or expected < 0)
        ):
            raise ValueError("Relationship scan phase/count corrupt")
        context_value = decode(context) if context is not None else None
        initialized = db.execute("SELECT 1 FROM ranges WHERE scan=? LIMIT 1", (sid,)).fetchone()
        if initialized and ((expected is not None) != metadata(layer)["native_counts"]):
            raise ValueError("Relationship native count evidence missing or unexpected")
        for phase_name in ("initial", "verify"):
            if not db.execute(
                "SELECT 1 FROM ranges WHERE scan=? AND phase=? LIMIT 1", (sid, phase_name)
            ).fetchone():
                if phase_name == "verify" and phase in ("verify", "complete"):
                    raise ValueError("Relationship verification ranges missing")
                if phase_name == "initial" and (
                    phase != "initial" or db.execute("SELECT 1 FROM edges WHERE scan=?", (sid,)).fetchone()
                ):
                    raise ValueError("Relationship initial ranges missing")
                continue
            end = MIN_ID
            for lo, hi, state, saved_count, saved_hash in db.execute(
                "SELECT lo,hi,state,count,hash FROM ranges WHERE scan=? AND phase=? ORDER BY lo,hi",
                (sid, phase_name),
            ):
                tick()
                if not MIN_ID <= lo <= hi <= MAX_ID or state not in ("pending", "split", "done"):
                    raise ValueError("Relationship range bounds/state corrupt")
                if state == "split":
                    if saved_count is not None or saved_hash is not None:
                        raise ValueError("Split relationship range has a result")
                    continue
                if lo != end:
                    raise ValueError("Relationship ranges overlap or leave an ID gap")
                end = hi + 1
                if state == "pending":
                    if (
                        saved_count is not None
                        or saved_hash is not None
                        or phase == "complete"
                        or phase_name == "initial"
                        and phase == "verify"
                    ):
                        raise ValueError("Relationship pending range disagrees with phase")
                    if (
                        phase_name == "initial"
                        and db.execute(
                            "SELECT 1 FROM edges WHERE scan=? AND target_oid BETWEEN ? AND ? LIMIT 1",
                            (sid, lo, hi),
                        ).fetchone()
                    ):
                        raise ValueError("Uncommitted relationship range has records")
                    continue
                entries = db.execute(
                    "SELECT target_oid,hash FROM edges WHERE scan=? AND target_oid BETWEEN ? AND ? ORDER BY target_oid",
                    (sid, lo, hi),
                )
                n = db.execute(
                    "SELECT count(*) FROM edges WHERE scan=? AND target_oid BETWEEN ? AND ?", (sid, lo, hi)
                ).fetchone()[0]
                if n != saved_count or range_hash(context_value if n else None, entries) != saved_hash:
                    raise ValueError("Relationship range record seal corrupt")
                if (
                    phase_name == "verify"
                    and db.execute(
                        "SELECT 1 FROM edges WHERE scan=? AND target_oid BETWEEN ? AND ? AND verified=0 LIMIT 1",
                        (sid, lo, hi),
                    ).fetchone()
                ):
                    raise ValueError("Verified relationship range has unverified records")
            if end != MAX_ID + 1:
                raise ValueError("Relationship range inventory incomplete")
        edges = db.execute(
            "SELECT count(*),coalesce(sum(verified),0) FROM edges WHERE scan=?", (sid,)
        ).fetchone()
        if phase in ("verify", "complete") and expected is not None and edges[0] != expected:
            raise ValueError("Relationship native count disagrees with checkpoint")
        if phase == "complete" and edges[0] != edges[1]:
            raise ValueError("Completed relationship scan has unverified edges")
    for hashed, verified, missing_body, node_hash, ctx, scan_ctx in db.execute(
        """SELECT e.hash, e.verified, n.body IS NULL, n.hash, n.context, s.context
           FROM edges e JOIN nodes n ON n.layer=e.target_layer AND n.oid=e.target_oid
           JOIN scans s ON s.id=e.scan"""
    ):
        tick()
        if missing_body or hashed != node_hash or ctx != scan_ctx or verified not in (0, 1):
            raise ValueError("Relationship edge record reference corrupt")
    row = db.execute("SELECT value FROM meta WHERE key='phase'").fetchone()
    phase = decode(row[0])
    if phase not in ("traverse", "verify_layers", "complete", "source_changed"):
        raise ValueError("Invalid relationship graph phase")
    if phase in ("verify_layers", "complete") and (
        counts["pending_nodes"]
        or counts["scans"] != counts["completed_scans"]
        or counts["edges"] != counts["verified_edges"]
    ):
        raise ValueError("Relationship graph completion disagrees with frontier")
    if phase == "complete" and db.execute("SELECT 1 FROM layers WHERE verified=0 LIMIT 1").fetchone():
        raise ValueError("Relationship metadata is not verified")
    return counts
