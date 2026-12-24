"""Resolve declared JSON fields only through an indexed, observed archive inventory."""

import hashlib
import re
from .dataset_source import decode
from .jsonl_spec import JSONLinesProblem
from .recipes import MISSING, canonical

FIELDS = "parent,name,member,sha,bytes,status,ordinal,directory"


def at(value, path):
    if path is None:
        return MISSING
    for token in path.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and set(value) == {"$number"}:
            return MISSING  # Original numeric values have no traversable members.
        if isinstance(value, dict) and set(value) == {"$object"}:
            value = dict(value["$object"])
        if isinstance(value, list):
            if not re.fullmatch(r"0|[1-9][0-9]*", token) or len(token) > 10:
                return MISSING
            index = int(token)
            if index >= len(value):
                return MISSING
            value = value[index]
        elif isinstance(value, dict) and token in value:
            value = value[token]
        else:
            return MISSING
    return value


def relative_name(value, base):
    if not value or value.startswith("/") or "\\" in value or "\0" in value or ":" in value.split("/", 1)[0]:
        return None
    parts = base.split("/") if base else []
    for part in value.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts) or None


def index_receipt(db, req, tick):
    hashed, count, size = hashlib.sha256(), 0, 0
    # Reject oversized SQLite values before materializing text into Python.
    if db.execute(
        "SELECT 1 FROM manifest_index WHERE "
        "length(CAST(parent AS BLOB))+length(CAST(name AS BLOB))+"
        "length(CAST(member AS BLOB))+length(CAST(sha AS BLOB))+"
        "length(CAST(status AS BLOB))>? LIMIT 1",
        (req.max_metadata_bytes,),
    ).fetchone():
        raise ValueError("Manifest member metadata exceeds bound")
    for row in db.execute("SELECT " + FIELDS + " FROM manifest_index ORDER BY parent,ordinal"):
        tick()
        raw = (canonical(row) + "\n").encode()
        count += 1
        size += len(raw)
        if count > req.max_manifest_members or size > req.max_manifest_index_bytes:
            raise ValueError("Manifest member index exceeds bound")
        if len(raw) > req.max_metadata_bytes or row[5] not in {"pending", "complete", "failed", "skipped"}:
            raise ValueError("Manifest member metadata corrupt or oversized")
        if not isinstance(row[1], str) or relative_name(row[1], "") != row[1]:
            raise ValueError("Manifest member name corrupt")
        if row[5] == "complete" and (not re.fullmatch(r"[a-f0-9]{64}", row[3]) or row[4] < 0):
            raise ValueError("Manifest member receipt corrupt")
        hashed.update(raw)
    return dict(rows=count, bytes=size, sha256=hashed.hexdigest())


def initialize_index(db, source, req, tick, existing):
    db.execute("""
      CREATE TABLE IF NOT EXISTS manifest_index(parent TEXT NOT NULL,name TEXT NOT NULL,member TEXT NOT NULL UNIQUE,
        sha TEXT NOT NULL,bytes INTEGER NOT NULL,status TEXT NOT NULL,ordinal INTEGER NOT NULL,directory INTEGER NOT NULL,
        PRIMARY KEY(parent,ordinal))
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS manifest_payload ON manifest_index(sha,parent,name) WHERE status='complete'"
    )
    db.execute("CREATE INDEX IF NOT EXISTS manifest_name ON manifest_index(parent,name,ordinal)")
    original = iter(())
    if (source.path / "archive-files.json").exists():
        original = source.db.execute(
            "SELECT source,json_extract(body,'$.name'),id,sha,bytes,status,ordinal,json_extract(body,'$.directory') "
            "FROM members ORDER BY source,ordinal"
        )
    saved = iter(db.execute("SELECT " + FIELDS + " FROM manifest_index ORDER BY parent,ordinal"))
    count = size = 0
    for row in original:
        tick()
        count += 1
        size += len((canonical(row) + "\n").encode())
        if count > req.max_manifest_members or size > req.max_manifest_index_bytes:
            raise ValueError("Manifest member index exceeds bound")
        if existing:
            if next(saved, None) != row:
                raise ValueError("Observed archive manifest index changed")
        else:
            db.execute("INSERT INTO manifest_index VALUES(?,?,?,?,?,?,?,?)", row)
    if existing and next(saved, None) is not None:
        raise ValueError("Manifest index contains unobserved members")
    return index_receipt(db, req, tick)


class ManifestResolver:
    def __init__(self, db, req, tick=lambda: None):
        self.db, self.req, self.tick = db, req, tick

    def aliases(self, key):
        rows = self.db.execute(
            "SELECT parent,name,member FROM manifest_index WHERE sha=? AND status='complete' ORDER BY parent,name LIMIT ?",
            (key, self.req.max_references_per_line + 1),
        ).fetchall()
        if len(rows) > self.req.max_references_per_line:
            raise JSONLinesProblem("manifest_reference_budget")
        return rows

    def resolve(self, lines, aliases):
        requests, wanted = [], set()
        total_references = 0
        for line in lines:
            self.tick()
            references = []
            line["file_references"] = references
            if line["_source"]["kind"] != "json" or not aliases:
                continue
            for path in self.req.manifest_fields:
                value = at(line["record"], path)
                if value is MISSING:
                    continue
                count = (len(value) if isinstance(value, list) else 1) * len(aliases)
                if count + len(references) > self.req.max_references_per_line:
                    raise JSONLinesProblem("manifest_reference_budget")
                total_references += count
                if total_references > self.req.max_references_per_batch:
                    raise JSONLinesProblem("manifest_batch_reference_budget")
                values = (
                    [(path + "/" + str(i), v) for i, v in enumerate(value)]
                    if isinstance(value, list)
                    else [(path, value)]
                )
                for pointer, text in values:
                    for parent, name, member in aliases:
                        ref = dict(
                            pointer=pointer,
                            value=text,
                            manifest=dict(archive_source=parent, name=name, member=member),
                            candidates=[],
                            status="unresolved",
                            reason="invalid_reference_type",
                        )
                        references.append(ref)
                        if not isinstance(text, str):
                            continue
                        paths = {}
                        for mode in (
                            ("archive_root", "record_directory")
                            if self.req.manifest_base == "auto"
                            else (self.req.manifest_base,)
                        ):
                            base = (
                                name.rsplit("/", 1)[0] if mode == "record_directory" and "/" in name else ""
                            )
                            target = relative_name(text, base)
                            if target is not None:
                                paths.setdefault(target, []).append(mode)
                        ref["candidates"] = [dict(name=k, bases=v) for k, v in sorted(paths.items())]
                        ref["reason"] = (
                            "missing_observed_member" if paths else "unsafe_or_nonrelative_reference"
                        )
                        wanted.update((parent, target) for target in paths)
                        requests.append((ref, line["record"], parent, paths))
        found = {}
        keys = sorted(wanted)
        count = 0
        # Preserve repeated TAR names as ambiguous observed members; never overwrite a match.
        for start in range(0, len(keys), 400):
            self.tick()
            batch = keys[start : start + 400]
            slots = ",".join("(?,?)" for _ in batch)
            query = (
                "WITH wanted(parent,name) AS (VALUES "
                + slots
                + ") SELECT "
                + ",".join("m." + f for f in FIELDS.split(","))
                + " FROM wanted w JOIN manifest_index m ON m.parent=w.parent AND m.name=w.name"
            )
            for row in self.db.execute(
                query + " ORDER BY m.parent,m.name,m.ordinal", [v for pair in batch for v in pair]
            ):
                count += 1
                if count > self.req.max_references_per_batch:
                    raise JSONLinesProblem("manifest_batch_reference_budget")
                found.setdefault((row[0], row[1]), []).append(dict(zip(FIELDS.split(","), row)))
        for ref, value, parent, paths in requests:
            matches = [m for name in sorted(paths) for m in found.get((parent, name), [])]
            if not matches:
                continue
            ref["matches"] = matches
            if len(matches) != 1:
                ref["reason"] = "ambiguous_observed_member"
                continue
            target = matches[0]
            if target["status"] != "complete" or target["directory"]:
                ref["reason"] = "observed_member_not_acquired"
                continue
            expected_bytes = at(value, self.req.manifest_bytes_field)
            expected_sha = at(value, self.req.manifest_sha256_field)
            if expected_bytes is not MISSING:
                ref["declared_bytes"] = expected_bytes
                if type(expected_bytes) is not int or expected_bytes < 0 or expected_bytes != target["bytes"]:
                    ref["reason"] = "declared_member_size_mismatch"
                    continue
            if expected_sha is not MISSING:
                ref["declared_sha256"] = expected_sha
                if (
                    not isinstance(expected_sha, str)
                    or not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha)
                    or expected_sha.lower() != target["sha"]
                ):
                    ref["reason"] = "declared_member_hash_mismatch"
                    continue
            ref.update(status="resolved", reason="unique_observed_member", target=target)
        return lines


def references(db, maximum=8000000, *, table="lines"):
    if table not in {"lines", "items"}:
        raise ValueError("Unknown manifest record table")
    for (body,) in db.execute(
        f"SELECT substr(CAST(body AS BLOB),1,?) FROM {table} WHERE kind='json' ORDER BY source,ordinal",
        (maximum + 1,),
    ):
        if len(body) > maximum:
            raise ValueError("JSONL reference record exceeds bound")
        value = decode(body)
        for index, ref in enumerate(value["file_references"], 1):
            yield {"source": value["_source"], "reference": index, **ref}
