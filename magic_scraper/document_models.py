"""Bind local document model weights to resumable extraction generations."""

import hashlib
import re
import shutil
import subprocess
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .batch import no_symlink
from .dataset_source import file_mark
from .downloads import CHUNK


def model_snapshot(path, tick, language=None):
    engines = {}
    for package in ("pymupdf", "pymupdf-layout"):
        try:
            engines[package] = version(package)
        except PackageNotFoundError:
            raise ValueError("Install the v3 pdf-extraction extra") from None
    if engines != {"pymupdf": "2.0", "pymupdf-layout": "2.0"}:
        raise ValueError("PDF engine version differs from the verified 2.0 contract")
    result = {"engines": engines, "models": []}
    if language is not None:
        executable = shutil.which("tesseract")
        result["engines"]["tesseract"] = "unavailable"
        if executable:
            result["engines"]["tesseract"] = subprocess.run(
                [executable, "--version"], capture_output=True, text=True, timeout=5, check=True
            ).stdout.splitlines()[0]
            listing = subprocess.run(
                [executable, "--list-langs"], capture_output=True, text=True, timeout=5, check=True
            )
            match = re.search(r'in "([^"]+)"', listing.stdout + listing.stderr)
            if not match:
                raise ValueError("Cannot identify the active Tesseract model directory")
            for name in sorted(set(language.split("+")) | {"osd"}):
                file = (Path(match[1]) / (name + ".traineddata")).resolve()
                if not file.is_file():
                    result["models"].append({"path": "tesseract/" + name, "missing": True})
                    continue
                mark, check = file_mark(file), hashlib.sha256()
                with file.open("rb") as stream:
                    while chunk := stream.read(CHUNK):
                        tick()
                        check.update(chunk)
                if file_mark(file) != mark:
                    raise ValueError("Tesseract model changed while hashing")
                result["models"].append(
                    {"path": "tesseract/" + name, "bytes": mark[2], "sha256": check.hexdigest()}
                )
    if path is None:
        return result
    try:
        result["engines"]["docling"] = version("docling")
    except PackageNotFoundError:
        raise ValueError("Install the v3 document-layout extra for Docling") from None
    if result["engines"]["docling"] != "2.145.0":
        raise ValueError("Docling version differs from the verified 2.145.0 contract")
    root = Path(path).expanduser().absolute()
    no_symlink(root)
    if not root.is_dir():
        raise ValueError("Docling model directory is missing; prepare the documented local model cache")
    total = 0
    for file in sorted(root.rglob("*")):
        if (
            ".cache" in file.parts
            or not file.is_file()
            or file.suffix not in (".json", ".safetensors", ".onnx")
        ):
            continue
        tick()
        no_symlink(file)
        mark, check = file_mark(file), hashlib.sha256()
        total += mark[2]
        if total > 5 * 1024**3 or len(result["models"]) >= 1000:
            raise ValueError("Docling model cache exceeds supported inventory bounds")
        with file.open("rb") as stream:
            while chunk := stream.read(CHUNK):
                tick()
                check.update(chunk)
        if file_mark(file) != mark:
            raise ValueError("Docling model changed while hashing")
        result["models"].append(
            {"path": str(file.relative_to(root)), "bytes": mark[2], "sha256": check.hexdigest()}
        )
    if not any("tableformer" in item["path"] for item in result["models"]):
        raise ValueError("Docling layout/table model cache is incomplete")
    return result
