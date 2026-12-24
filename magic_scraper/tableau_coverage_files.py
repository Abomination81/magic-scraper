"""Audit retained metadata artifacts locally; does not contact Tableau."""

import argparse
import hashlib
import inspect
import json
import os
import tempfile
from pathlib import Path

from .tableau_coverage import audit_tableau

MAX_INPUT_BYTES = 64 * 1024 * 1024


def object_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON object key")
        value[key] = item
    return value


def read(path, max_input_bytes=MAX_INPUT_BYTES):
    path = Path(path)
    if type(max_input_bytes) is not int or not 1 <= max_input_bytes <= 1024 * 1024 * 1024:
        raise ValueError("max_input_bytes must be a positive integer at most 1 GiB")
    if path.stat().st_size > max_input_bytes:
        raise ValueError("Input artifact exceeds max_input_bytes")
    raw = path.read_bytes()
    if len(raw) > max_input_bytes:
        raise ValueError("Input artifact exceeds max_input_bytes")

    def constant(value):
        raise ValueError("Non-finite JSON number: " + value)

    return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=constant), {
        "path": str(path.resolve()),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
    }


def run_audit(
    inventory_path,
    output_path,
    *,
    field_profile_path=None,
    collection_report_path=None,
    required_fields=None,
    max_input_bytes=MAX_INPUT_BYTES,
):
    """Write one local report and return a compact artifact summary; never contact a source."""
    inputs = {}
    inventory, inputs["inventory"] = read(inventory_path, max_input_bytes)
    options = {"required_fields": required_fields}
    for name, path in (
        ("field_profile", field_profile_path),
        ("collection_report", collection_report_path),
    ):
        if path:
            options[name], inputs[name] = read(path, max_input_bytes)
    result = audit_tableau(inventory, **options)
    result["inputs"] = inputs
    result["module_sha256"] = hashlib.sha256(Path(inspect.getfile(audit_tableau)).read_bytes()).hexdigest()
    output = Path(output_path)
    if output.is_symlink() or str(output.resolve()) in {item["path"] for item in inputs.values()}:
        raise ValueError("Output must be separate from input artifacts and not a symbolic link")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".coverage-", dir=output.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(result, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
        os.replace(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)
    raw = output.read_bytes()
    return {
        "interfaces": len(result["interfaces"]),
        "output": str(output.resolve()),
        "artifact": {
            "path": str(output.resolve()),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
        },
        "source_record_completeness": result["source_record_completeness"],
        "source_field_completeness": result["source_field_completeness"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", required=True)
    parser.add_argument("--field-profile")
    parser.add_argument("--collection-report")
    parser.add_argument("--required-field", action="append", default=[])
    parser.add_argument("--max-input-bytes", type=int, default=MAX_INPUT_BYTES)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    result = run_audit(
        args.inventory,
        args.out,
        field_profile_path=args.field_profile,
        collection_report_path=args.collection_report,
        required_fields=args.required_field,
        max_input_bytes=args.max_input_bytes,
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
