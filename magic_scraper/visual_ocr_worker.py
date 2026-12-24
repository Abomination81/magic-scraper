"""Local-only PP-OCRv6 small inference. Invoked in a killable subprocess."""

import hashlib
import importlib.metadata
import json
import math
import sys
from pathlib import Path


def run(data):
    from .batch import no_symlink

    options = data["options"]
    models = {}
    for name in ("detection", "recognition"):
        spec = options[name]
        path = Path(spec["path"]).expanduser().absolute()
        no_symlink(path)
        if not path.is_file():
            raise ValueError("visual_ocr_model_missing")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != spec["sha256"]:
                raise ValueError("visual_ocr_model_hash_mismatch")
        models[name] = path
    # Explicit files prevent the library's default automatic model download.
    from rapidocr import RapidOCR
    from rapidocr.utils.typings import ModelType, OCRVersion

    params = {
        "Global.use_cls": False,
        "Global.log_level": "error",
        "Global.text_score": 0.0,
        "Det.model_path": str(models["detection"]),
        "Rec.model_path": str(models["recognition"]),
        "Det.ocr_version": OCRVersion.PPOCRV6,
        "Rec.ocr_version": OCRVersion.PPOCRV6,
        "Det.model_type": ModelType.SMALL,
        "Rec.model_type": ModelType.SMALL,
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    }
    output = RapidOCR(params=params)(data["image"])
    regions, chars, truncated = [], 0, False
    if output.boxes is not None:
        for text, score, polygon in zip(output.txts, output.scores, output.boxes):
            if len(regions) >= options["max_regions"] or chars + len(text) > options["max_text_chars"]:
                truncated = True
                break
            coords = [[float(x), float(y)] for x, y in polygon]
            if not math.isfinite(float(score)) or any(
                not math.isfinite(v) for point in coords for v in point
            ):
                raise ValueError("visual_ocr_nonfinite_output")
            chars += len(text)
            regions.append({"text": text, "confidence": float(score), "polygon": coords})
    return {
        "status": "partial" if truncated else "observed",
        "regions": regions,
        "truncated": truncated,
        "engine": "rapidocr_ppocrv6_small_onnx",
        "versions": {name: importlib.metadata.version(name) for name in ("rapidocr", "onnxruntime")},
        "models": {name: options[name]["sha256"] for name in models},
        "confidence_is_calibrated": False,
        "structure_verified": False,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(run(json.loads(sys.stdin.read(20000))), ensure_ascii=False))
    except Exception as exc:
        reason = (
            str(exc) if isinstance(exc, ValueError) and str(exc).startswith("visual_") else type(exc).__name__
        )
        print(json.dumps({"status": "failed", "reason": reason, "regions": []}))
