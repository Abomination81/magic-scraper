"""Sealed archive inventories and deterministic derived file catalogs."""

import hashlib
import re
from pathlib import Path
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import decode, file_mark
from .recipes import canonical


def payload_path(directory, sha):
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("Invalid archive payload digest")
    path = Path(directory) / "payloads" / (sha + ".bin")
    no_symlink(path.parent)
    no_symlink(path)
    return path


def verify_payload(path, sha, size, tick):
    no_symlink(path)
    mark = file_mark(path)
    if mark[2] != size:
        raise ValueError("Archive payload size changed")
    hashed = hashlib.sha256()
    with path.open("rb") as stream:
        while raw := stream.read(65536):
            tick()
            hashed.update(raw)
    if hashed.hexdigest() != sha or file_mark(path) != mark:
        raise ValueError("Archive payload hash changed")
    return mark


def row_value(row):
    key, source, ordinal, body, status, sha, size, reason = row
    return dict(
        id=key,
        source=source,
        ordinal=ordinal,
        entry=decode(body),
        status=status,
        sha256=sha,
        bytes=size,
        reason=reason,
    )


def rows(db):
    for row in db.execute(
        "SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members ORDER BY source,ordinal"
    ):
        yield row_value(row)


def seal(value):
    return digest(canonical(value))


def member_id(source, entry):
    return digest(canonical([source, entry]))


def sources(db):
    for (raw,) in db.execute("SELECT body FROM sources ORDER BY id"):
        yield decode(raw)


def integrity(gzip=False, mixed=False, tar=False):
    if mixed:
        return "verified_acquired_container_members_and_sha256"
    if tar:
        return "verified_acquired_tar_headers_framing_and_sha256"
    return (
        "verified_acquired_gzip_headers_crc_isize_and_sha256"
        if gzip
        else "verified_acquired_zip_member_crc_and_sha256"
    )


def associations(db, directory):
    for ordinal, row in enumerate(
        db.execute(
            "SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members WHERE status='complete' ORDER BY source,ordinal"
        ),
        1,
    ):
        value = row_value(row)
        entry = value["entry"]
        yield dict(
            ordinal=ordinal,
            task=value["sha256"],
            item=dict(
                name=entry["name"],
                source_kind="archive_member",
                provenance=dict(
                    archive_source=value["source"],
                    member=value["id"],
                    member_ordinal=value["ordinal"],
                    original_name=entry["original_name"],
                    source_catalog=str(Path(directory) / "sources.jsonl"),
                    parent_associations=str(Path(directory) / "source-associations.jsonl"),
                ),
            ),
            status="complete",
            file=str(payload_path(directory, value["sha256"])),
            result=dict(
                sha256=value["sha256"],
                bytes=value["bytes"],
                integrity=integrity(entry.get("format") == "gzip", tar=entry.get("format") == "tar"),
            ),
        )


def files(db, directory):
    for sha, size, small, name, count, gzip_count, tar_count in db.execute(
        "SELECT sha,max(bytes),min(bytes),min(json_extract(body,'$.name')),count(*),"
        "sum(CASE WHEN json_extract(body,'$.format')='gzip' THEN 1 ELSE 0 END), "
        "sum(CASE WHEN json_extract(body,'$.format')='tar' THEN 1 ELSE 0 END) "
        "FROM members WHERE status='complete' GROUP BY sha ORDER BY sha"
    ):
        if size != small:
            raise ValueError("Archive content identity has inconsistent sizes")
        yield dict(
            task=sha,
            item=dict(name=name, source_kind="archive_member", associations=count),
            status="complete",
            file=str(payload_path(directory, sha)),
            result=dict(
                sha256=sha,
                bytes=size,
                integrity=integrity(
                    gzip_count == count,
                    (0 < gzip_count < count) or (0 < tar_count < count),
                    tar=tar_count == count,
                ),
            ),
        )


def validate_members(db, limits, tick):
    from .tar_state import TarValidation

    with TarValidation(db, limits, tick) as tar:
        count = 0
        for row in db.execute(
            "SELECT id,source,ordinal,substr(CAST(body AS BLOB),1,?),status,sha,bytes,reason,seal "
            "FROM members ORDER BY source,ordinal",
            (limits.max_metadata_bytes + 1,),
        ):
            tick()
            count += 1
            if len(row[3]) > limits.max_metadata_bytes:
                raise ValueError("Archive metadata exceeds bound")
            value = row_value(row[:-1])
            entry = value["entry"]
            if (
                value["id"] != member_id(value["source"], entry)
                or value["ordinal"] != entry["ordinal"]
                or seal(value) != row[-1]
            ):
                raise ValueError("Archive member checkpoint seal corrupt")
            tar.inspect(value)
            if entry.get("format") == "gzip":
                from .gzip_state import validate_gzip

                validate_gzip(db, value, limits, tick)
            elif entry.get("format") not in {None, "tar"}:
                raise ValueError("Unsupported archive member format")
            if value["status"] not in {"pending", "complete", "failed", "skipped"}:
                raise ValueError("Archive member state corrupt")
            if value["status"] == "complete":
                if not re.fullmatch(r"[a-f0-9]{64}", value["sha256"]):
                    raise ValueError("Invalid archive payload digest")
                if (
                    not entry["selected"]
                    or entry["directory"]
                    or value["bytes"] != entry["declared_bytes"]
                    or value["reason"]
                ):
                    raise ValueError("Archive completed member receipt corrupt")
            elif value["sha256"] or value["bytes"]:
                raise ValueError("Uncommitted archive member has a payload receipt")
    return count
