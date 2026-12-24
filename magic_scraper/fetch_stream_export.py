"""Verified binary exports of accepted content-decoded stream byte prefixes."""

import hashlib
import os
import time

from .batch import no_symlink
from .dataset_source import file_mark
from .downloads import hash_file


def path_for(store, key, sequence):
    name = hashlib.sha256(key.encode()).hexdigest() + f"-{sequence}.bin"
    return store.events.directory / "event-streams" / name


def expected(store, key, sequence, deadline):
    hashed, size = hashlib.sha256(), 0
    for chunk in store.raw_chunks(key, upto=sequence):
        if time.monotonic() > deadline:
            raise ValueError("Stream export validation time bound exceeded")
        hashed.update(chunk)
        size += len(chunk)
    return {"path": str(path_for(store, key, sequence)), "sha256": hashed.hexdigest(), "bytes": size}


def check_file(path, receipt, deadline):
    no_symlink(path)
    if path.exists():
        mark = file_mark(path)
        if (
            path.stat().st_size != receipt["bytes"]
            or hash_file(path, deadline=deadline).hexdigest() != receipt["sha256"]
            or file_mark(path) != mark
        ):
            raise ValueError("Saved stream byte export changed")


def validate_exports(store):
    deadline = time.monotonic() + store.events.options.max_validation_seconds
    saved = store.events.get("stream_exports", {})
    if not isinstance(saved, dict) or len(saved) > len(store.opened):
        raise ValueError("Stream export inventory corrupt")
    for key, entry in saved.items():
        if (
            key not in store.opened
            or set(entry) != {"sequence", "artifact"}
            or type(entry["sequence"]) is not int
            or not 0 <= entry["sequence"] <= store.sequences[key]
        ):
            raise ValueError("Stream export prefix corrupt")
        receipt = expected(store, key, entry["sequence"], deadline)
        if entry["artifact"] != receipt:
            raise ValueError("Stream export receipt differs from original byte journal")
        check_file(path_for(store, key, entry["sequence"]), receipt, deadline)


def export(store):
    store.validate()
    directory = store.events.directory / "event-streams"
    no_symlink(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    saved = store.events.get("stream_exports", {})
    deadline = time.monotonic() + store.events.options.max_validation_seconds
    for key in store.opened:
        sequence = store.sequences[key]
        receipt = expected(store, key, sequence, deadline)
        path = path_for(store, key, sequence)
        check_file(path, receipt, deadline)
        # The journal-derived receipt precedes the file write. A crash during
        # materialization leaves a missing, rebuildable output with its original
        # authority intact. Versioned paths preserve older exported prefixes.
        saved[key] = {"sequence": sequence, "artifact": receipt}
        with store.db:
            store.events.set("stream_exports", saved)
        if path.exists():
            continue
        tmp = path.with_suffix(".tmp")
        no_symlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as output:
                for chunk in store.raw_chunks(key, upto=sequence):
                    if time.monotonic() > deadline:
                        raise ValueError("Stream export time bound exceeded")
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        check_file(path, receipt, deadline)
    return {
        "event_stream_" + hashlib.sha256(key.encode()).hexdigest(): value["artifact"]
        for key, value in saved.items()
    }
