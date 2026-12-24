"""Verified gzip streams become one content-addressed logical archive member."""

import fnmatch
import os
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

from .archive_spec import ArchiveProblem
from .archive_state import payload_path, row_value, verify_payload
from .archive_zip import member_name
from .batch import no_symlink
from .batch_spec import digest
from .dataset_source import bounded_json
from .gzip_reader import decode_gzip
from .gzip_spec import named_gzip, selected_gzip


def is_gzip_source(job, source):
    options = job.request.gzip
    if options is None:
        return False
    content_type = source["item"].get("content_type") or source.get("observed_content_type", "")
    return selected_gzip(options, source["name"], content_type, bytes.fromhex(source["magic"])) or any(
        named_gzip(name)
        for name in job.source.selected_names(
            source["id"], job.request.include, job.request.exclude, url_names=True
        )
    )


def logical_name(job, source):
    req, observed, candidates, size = job.request, set(), set(), 0
    for name in job.source.selected_names(source["id"], req.include, req.exclude, url_names=True):
        job.tick()
        if name in observed:
            continue
        size += len(name.encode()) + 4
        if size > req.max_metadata_bytes:
            raise ArchiveProblem("gzip_name_metadata_budget")
        observed.add(name)
        lower = name.lower()
        if lower.endswith(".tgz"):
            candidates.add(name[:-4] + ".tar")
        elif lower.endswith(".gzip"):
            candidates.add(name[:-5])
        elif lower.endswith(".gz"):
            candidates.add(name[:-3])
    if req.gzip.logical_name:
        name, origin = req.gzip.logical_name, "declared"
    elif len(candidates) == 1:
        name, origin = candidates.pop(), "observed_source_name"
    else:
        raise ArchiveProblem("gzip_logical_name_ambiguous" if candidates else "gzip_logical_name_required")
    if member_name(name) != name or name.endswith("/"):
        raise ArchiveProblem("unsafe_gzip_logical_name")
    return name, origin, sorted(observed)


def extract_gzip(job, source):
    req, db = job.request, job.store.db
    key = source["id"]
    old = db.execute(
        "SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members WHERE source=? ORDER BY ordinal",
        (key,),
    ).fetchall()
    if len(old) > 1:
        raise ValueError("Gzip stream must have one logical member")
    previous = row_value(old[0]) if old else None
    complete = previous is not None and previous["status"] == "complete"
    name, origin, observed = logical_name(job, source)
    selected = any(fnmatch.fnmatchcase(name, p) for p in req.members) and not any(
        fnmatch.fnmatchcase(name, p) for p in req.exclude_members
    )
    if selected and not complete:
        if job.attempted >= req.max_members_per_run:
            raise ArchiveProblem("archive_member_budget")
        job.attempted += 1
    stage = job.directory / "staging" / (digest("gzip:" + key) + ".part")
    no_symlink(stage)
    size, writable = 0, True
    try:
        with ExitStack() as stack:
            stream = stack.enter_context(Path(source["file"]).open("rb"))
            target = stack.enter_context(stage.open("xb")) if selected and not complete else None
            if target:
                os.chmod(stage, 0o600)

            def write(raw):
                nonlocal size, writable
                job.tick(complete)
                size += len(raw)
                if size > req.max_expanded_bytes:
                    raise ArchiveProblem("archive_expanded_byte_budget")
                if size > max(1, source["bytes"]) * req.max_compression_ratio:
                    raise ArchiveProblem("archive_compression_ratio_budget")
                if complete:
                    job.replay_bytes += len(raw)
                    return
                job.read_bytes += len(raw)
                if selected and size > req.max_member_bytes:
                    raise ArchiveProblem("archive_member_byte_budget")
                if job.read_bytes > req.max_expanded_bytes_per_run:
                    raise ArchiveProblem("archive_run_byte_budget")
                if target:
                    if job.disk_bytes + size > req.max_output_bytes:
                        writable = False
                    if writable:
                        target.write(raw)

            receipt = decode_gzip(stream, write, req.gzip, tick=lambda: job.tick(complete))
            if (
                receipt["compressed_bytes"] != source["bytes"]
                or receipt["compressed_sha256"] != source["sha256"]
            ):
                raise ValueError("Gzip source changed during decompression")
            if target:
                target.flush()
                os.fsync(target.fileno())
        entry = dict(
            format="gzip",
            ordinal=1,
            name=name,
            original_name=name,
            name_source=origin,
            observed_names=observed,
            directory=False,
            selected=selected,
            declared_bytes=size,
            size_basis="verified_decompression",
            compressed_bytes=source["bytes"],
            unsupported_reason="",
            gzip=receipt,
        )
        try:
            bounded_json(entry, req.max_metadata_bytes)
        except ValueError as exc:
            raise ArchiveProblem("archive_metadata_byte_budget") from exc
        job.inventory(key, SimpleNamespace(entries=[(None, entry)], comment_sha256=""))
        if complete:
            if previous["sha256"] != receipt["sha256"] or previous["bytes"] != size:
                raise ValueError("Committed gzip member differs from original container")
            job.member_replays += 1
        elif selected:
            value = row_value(
                db.execute(
                    "SELECT id,source,ordinal,body,status,sha,bytes,reason FROM members WHERE source=?",
                    (key,),
                ).fetchone()
            )
            dest = payload_path(job.directory, receipt["sha256"])
            if dest.exists():
                verify_payload(dest, receipt["sha256"], size, job.tick)
            else:
                if not writable:
                    raise ArchiveProblem("archive_output_byte_budget")
                os.replace(stage, dest)
                job.disk_bytes += size
                fd = os.open(dest.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            value.update(status="complete", sha256=receipt["sha256"], bytes=size, reason="")
            with db:
                job.save_member(value)
            job.added += 1
    finally:
        stage.unlink(missing_ok=True)
