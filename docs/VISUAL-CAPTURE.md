# Canvas pixels and local text recognition

The opt-in `visual_capture` field on an `ExploreRequest` records composited canvas rectangles from the current viewport. Existing UI exploration supplies clicks, frames, open shadow roots, scroll paths and popup targets. Pixel hashes join DOM state fingerprints so a canvas update can create another state even when its HTML does not change.

Use `visual_capture: {}` for image preservation only. `browser: "auto"` selects Chromium when this option requires rendering. Explicit Obscura is rejected because it does not supply screenshots. The existing request scope, exact host/port grants, robots and read-action policies still apply to the page and its resources.

Each PNG is retained with byte and decoded-pixel hashes, dimensions and source state/frame/target/selector information. `visual-assets.jsonl` associates those images with observed states. `acquire-site` pins the manifest and each image in its existing snapshot store. A finished browser frontier reuses the saved evidence without reopening the browser. Missing, altered or symlinked evidence is rejected. Old checkpoints without this option keep their existing request identity and state fingerprints.

Optional `visual_capture.ocr` runs local RapidOCR 3.10.0 / ONNX Runtime 1.31.1 with PP-OCRv6 small detection and recognition models. Both model files must exist and match supplied SHA-256 values before inference. No model downloads occur during production inference. Text observations retain polygons and model confidence; confidence is not calibrated and table structure is not verified. OCR failures retain the original images and mark capture incomplete. Finished replay does not require the original model files. With `retry_failed: true` (CLI `--retry-failed`), failed or truncated OCR runs again from its verified local image. A successful retry clears the resolved incomplete flag; a failed retry preserves prior partial text. Each completed local result is checkpointed before processing another image.

```json
{
  "max_images": 100,
  "max_total_bytes": 100000000,
  "ocr": {
    "detection": {
      "path": "/absolute/local/models/PP-OCRv6_det_small.onnx",
      "sha256": "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f"
    },
    "recognition": {
      "path": "/absolute/local/models/PP-OCRv6_rec_small.onnx",
      "sha256": "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884"
    }
  }
}
```

The example hashes identify the RapidAI v3.10.0 converted artifacts tested here. The placeholder paths must point to those files. The optional `visual-capture` extra declares Playwright/Pillow; `visual-ocr` adds the tested RapidOCR/ONNX Runtime versions. Existing retained-v2 vision extras remain unchanged.

Pass this JSON file to `explore --visual-capture /absolute/path/visual.json`, or place its contents in a browser job's `visual_capture` field for MCP and `acquire-site`. The existing `explore` CLI returns exit code 2 for partial whole-site coverage even when its eligible frontier is exhausted; inspect the returned status and evidence.

Limits cover images, canvases per frame, per-image pixels/bytes, total retained bytes, screenshot time, and OCR time/regions/text. Budgets and OCR failures are explicit in coverage. Capture budget exhaustion leaves the root or action branch pending. Larger capture or OCR ceilings can resume the same generation; model identity and capture scope remain fixed. Lower limits that cannot admit retained evidence are rejected. Screenshot crops do not automatically scroll a canvas into view. Off-screen and occluded content, visual-only controls, closed shadow roots, canvas charts/maps, animations and arbitrary table structure remain incomplete. This does not claim universal access or universal OCR accuracy.

The [local OCR example](../examples/visual-ocr-local.json) supplies model hashes and example paths. The distribution contains no model weights. Update the paths for your installation, verify the files and configure the hashes before running. See the [visual capture tests](../tests/test_visual_capture.py) for synthetic canvas fixtures and local replay.
