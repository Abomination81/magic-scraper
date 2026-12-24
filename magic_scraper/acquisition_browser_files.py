"""Immutable captured-byte handoffs into existing local document extractors."""

import os
import shutil
import time

from .artifacts import atomic_write
from .batch_spec import digest, read_json
from .browser_file_spec import manifest, payload_path, validate_capture, verify_payload
from .recipes import canonical
from .delimited_spec import named_delimited
from .spreadsheet_spec import named_spreadsheet
from .archive_spec import named_archive
from .gzip_spec import selected_gzip
from .tar_spec import selected_tar
from .jsonl_spec import selected_jsonlines
from .jsondoc_spec import selected_jsondocument
from .browser_inspection import verify_inspection
from .acquisition_store import AcquisitionLimit


def browser_file_handoffs(a, job, artifacts):
    if "browser_files" not in artifacts:
        return
    value = read_json(artifacts["browser_files"]["path"], a.request.max_record_bytes)[0]
    records = value["records"]
    started = time.monotonic()

    def tick():
        if time.monotonic() - started > a.request.max_validation_seconds:
            raise AcquisitionLimit("browser_file_inspection_time_budget")

    if value != manifest(records):
        raise ValueError("Browser capture manifest inventory changed")
    for raw in records:
        row = validate_capture(raw)
        source = payload_path(a.job_directory(job), row.sha256)
        verify_payload(source, raw, tick)
        inspection = verify_inspection(source, raw, tick)
        payload = a.snapshots.capture(source)
        reference = {
            "browser_job": job["id"],
            "browser_capture": row.id,
            "capture_manifest": artifacts["browser_files"],
            "browser_report": artifacts["browser_report"],
            "payload": payload,
        }
        a.store.put("native_file", digest(canonical([job["id"], row.id])), reference)
        if not inspection["eligible"]:
            a.issue(row.id, "browser_file_quarantined:" + inspection["classification"], reference)
            continue
        with source.open("rb") as stream:
            magic = stream.read(
                512 if a.request.archive is not None and a.request.archive.tar is not None else 4
            )
        kind = "pdf" if magic.startswith(b"%PDF") else "parquet" if magic.startswith(b"PAR1") else ""
        if a.request.archive is not None and selected_tar(a.request.archive.tar, row.name, "", magic):
            kind = "archive"
        if a.request.archive is not None and selected_gzip(a.request.archive.gzip, row.name, "", magic):
            kind = "archive"
        if not kind and a.request.delimited is not None and named_delimited(row.name):
            kind = "delimited"
        enabled = kind == "pdf" and a.request.extract_pdf or kind == "parquet" and a.request.extract_parquet
        enabled = enabled or kind == "delimited" and a.request.delimited is not None
        enabled = enabled or kind == "archive" and a.request.archive is not None
        if not kind and selected_jsonlines(row.name, "", a.request.jsonlines):
            kind = "jsonlines"
            enabled = True
        if not kind and a.request.spreadsheet is not None and named_spreadsheet(row.name):
            kind = "spreadsheet"
            enabled = True
        if (
            not kind
            and a.request.archive is not None
            and named_archive(row.name, gzip=a.request.archive.gzip, tar=a.request.archive.tar)
        ):
            kind = "archive"
            enabled = True
        if not kind and selected_jsondocument(row.name, "", a.request.jsondocuments):
            kind = "jsondocuments"
            enabled = True
        if not enabled:
            a.issue(row.id, "browser_file_preserved_without_automatic_extraction", reference)
            continue
        # One immutable extractor source per content/name/profile/generation. Later matching
        # captures add workflow lineage without mutating an already-sealed extraction source.
        key = digest(canonical([row.sha256, row.name, row.profile_identity, row.generation]))
        relative = "browser-sources/" + key
        directory = a.snapshots.check_path(a.directory / relative)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest = a.snapshots.check_path(payload_path(directory, row.sha256))
        dest.parent.mkdir(mode=0o700, exist_ok=True)
        if not dest.exists():
            try:
                os.link(payload["path"], dest)
            except OSError:
                stage = a.snapshots.check_path(dest.with_suffix(".part"))
                # The acquisition lock owns this staging name. A crash must not
                # publish a partial payload under its permanent content hash.
                stage.unlink(missing_ok=True)
                try:
                    with open(payload["path"], "rb") as source_stream, stage.open("xb") as target_stream:
                        os.chmod(stage, 0o600)
                        shutil.copyfileobj(source_stream, target_stream, 1024 * 1024)
                        target_stream.flush()
                        os.fsync(target_stream.fileno())
                    verify_payload(stage, raw)
                    os.replace(stage, dest)
                finally:
                    stage.unlink(missing_ok=True)
            fd = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        verify_payload(dest, raw)
        descriptor = a.snapshots.check_path(directory / "browser-files.json")
        if descriptor.exists():
            previous = read_json(descriptor, a.request.max_record_bytes)[0]
            if previous != manifest(previous["records"]) or len(previous["records"]) != 1:
                raise ValueError("Immutable browser extraction source corrupt")
            first = validate_capture(previous["records"][0])
            if [first.sha256, first.name, first.profile_identity, first.generation] != [
                row.sha256,
                row.name,
                row.profile_identity,
                row.generation,
            ]:
                raise ValueError("Immutable browser extraction source changed")
        else:
            atomic_write(descriptor, canonical(manifest([raw])))
        a.snapshots.pin(dest)
        a.snapshots.pin(descriptor)
        a.enqueue(
            kind,
            {
                "source": job["id"],
                "browser_file_source": relative,
                "format": kind,
                **({"browser_file_validation_version": 1} if row.inspection is not None else {}),
            },
            reference,
            job["id"],
        )
