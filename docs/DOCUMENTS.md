# PDF extraction

`extract-documents` and MCP `extract_pdf_documents` turn completed v3 file queues into resumable PDF page records and binary artifacts. The source can be a normal download batch, an ArcGIS attachment `downloads/` directory, or a Hub acquisition `downloads/` directory. Originals stay in the acquisition queue.

```sh
uv pip install --python .venv/bin/python --constraint requirements-v3.lock -e '.[pdf-extraction]'
.venv/bin/magic-scraper extract-documents --spec examples/pdf-documents.json --out runs/documents
```

Edit `source_dir` in the example to a completed file queue. Core discovery and MCP startup do not import the optional PDF/ML engines. This adapter is verified with PyMuPDF 2.0 and its layout package 2.0. Tesseract is an external executable; the verified local version is 5.5.2 with `eng` and `osd` language data. Poppler is used for independent test fixtures and validation, not extraction at runtime. Worker process-group termination currently targets Unix/macOS.

## What is retained

- Every selected PDF's acquisition identity, checksum, associations, metadata, outline, page inventory, and embedded-file inventory. Selection considers every association name and recognizes PDF magic without a filename extension.
- Native text, individual words and spans, font/size information, coordinates, crop/media boxes and rotation. There is no arbitrary 200,000-character document truncation.
- Per-page OCR when native text is sparse, unmapped glyphs appear, substantial image areas exist, or vector density suggests outlined text. `ocr: always` and `ocr: never` override routing. Full native and OCR results remain separate; an additional merged view excludes OCR words that overlap legible native words.
- Native table cells with row/column positions, boxes, duplicate headings, and unresolved/spanned slots. Optional Docling TableFormer results retain cell boxes, explicit row/column spans, header flags, and diagnostic confidence separately.
- AcroForm widget occurrences, stored values, choices, flags and boxes; annotation information; declared links; page images/masks; page previews; document and annotation attachments. Widget values and appearance text can disagree; both sources remain available. Form JavaScript is not executed.

Coordinates are unrotated page points; `unrotated_width`/`unrotated_height` describe that frame. Preview PNGs follow page rotation, with `width`/`height` describing the rotated page. Unit checkpoint numbers are zero-based; each page record's `number` is one-based. Native image extraction can re-encode images; the original PDF preserves its original compressed streams.

## Optional scanned-table layout

```sh
uv pip install --python .venv/bin/python --constraint requirements-v3.lock -e '.[document-layout]'
.venv/bin/python - <<'PY'
from pathlib import Path
from docling.utils.model_downloader import download_models
download_models(
    output_dir=Path('.magic-scraper/models/docling'),
    with_layout=True, with_tableformer=True, with_tableformer_v2=False,
    with_code_formula=False, with_picture_classifier=False,
    with_rapidocr=False, progress=False,
)
PY
```

Set `docling_models_dir` to that absolute local directory in the request. The verified adapter uses Docling 2.145.0, CPU processing with two threads, Tesseract full-page OCR and TableFormer. Initial model preparation downloads approximately 669 MiB in the tested configuration. Extraction itself sets Hugging Face/Transformers offline mode and uses the prepared cache. It does not download repository code or initialize a VLM.

Engine versions and local model-file hashes, including requested Tesseract language data, are recorded and checked before and after extraction. Changed engines, model bytes, OCR semantics, language, table mode, or source content require a new output generation. Adding a previously unavailable OCR engine also requires a new generation. Limits and `retry_failed` can change on resume.

## Resume, failure, and coverage

Each PDF page or document-level attachment is one unit. SQLite commits the unit record, binary index and progress together after binary bytes are flushed. A killed caller resumes committed units; only uncommitted archive suffix bytes are discarded. Duplicate payloads share content-addressed ranges. Worker temporary directories left by a forcibly killed caller may require later cleanup after its workers exit.

`max_units_per_run` bounds attempted units, including retried units. `units_added_this_run` counts successfully committed units, including replacements of prior review records. `retry_failed: true` retries failed inventories, failed units and review units. A failed review retry retains its previous evidence and records the new error. Earlier binary ranges remain retained when replacing a review record.

Each unit runs in a separate process with wall-time, CPU and output bounds. Encrypted/password-required or malformed PDFs remain failed sources. Disabled, unavailable or failed OCR on a flagged page produces review evidence. Non-successful Docling conversion is a review issue. These states prevent `accepted: true`; they do not hide partial evidence. A nonzero CLI exit status of 2 indicates an unaccepted result, including an ordinary run-budget stop.

When the total run deadline expires, the current unit remains pending and an ordinary rerun resumes it. When the separate `worker_timeout` expires first, the unit is failed and needs `retry_failed: true`. Cleanup signals only a still-running worker, avoiding use of a process-group ID after the worker has been reaped.

`accepted` means the selected acquired PDF units were processed without recorded extraction issues. It does **not** certify perfect text recognition, reading order, table detection, or all content in a remote website. Empty OCR, missed visual regions, complex scripts, handwriting, formulas, chart semantics, dynamic XFA forms, multimedia and arbitrary document formats need separate accuracy work. The verified mixed fixture has 15 labeled table cells and a rotated scan; that is not a broad document benchmark.

Native libraries may allocate before a Python bound can run. Process isolation and timeouts are not a hard memory or security sandbox. Record-plus-binary output bounds exclude SQLite, export catalogs, model caches and temporary-file overhead. Validation and exports are outside the extraction deadline. Checkpoints and extracted values remain private plaintext files.

## Artifacts and reconciliation

`report.json` summarizes coverage and errors. `sources.jsonl`, `units.jsonl`, `associations.jsonl`, and `links.jsonl` retain inventory/provenance. `records.jsonl` wraps each extracted value with `_source` identifying its acquired file, unit kind and number. `blobs.jsonl` indexes `blobs.bin` by SHA-256, offset and byte length; attachment filenames are metadata and never become filesystem paths.

```python
import hashlib, json
from pathlib import Path
folder = Path('runs/documents')
records = (json.loads(line) for line in (folder/'records.jsonl').open())
page = next(row['record'] for row in records if row['_source']['kind'] == 'page')
ref = page['preview']['$binary']
with (folder/'blobs.bin').open('rb') as stream:
    stream.seek(ref['offset'])
    image = stream.read(ref['bytes'])
assert hashlib.sha256(image).hexdigest() == ref['sha256']
```

Dataset reconciliation recognizes document directories, validates checkpoint rows and binary bytes/references, unwraps `record`, and retains `_source` provenance. Partial documents fail the default complete-source policy. For comparisons between independently generated archives, project stable fields or content hashes; physical binary offsets may differ. Links are exported as `declared_not_followed`; extraction never visits them or submits a form.

PyMuPDF's upstream [README](https://github.com/pymupdf/PyMuPDF/blob/main/README.md) identifies AGPL/commercial licensing. Preserve that dependency decision in any distribution plan. API references: [PyMuPDF Page](https://pymupdf.readthedocs.io/en/latest/page.html), [Docling OCR example](https://github.com/docling-project/docling/blob/main/docs/examples/full_page_ocr.py), and [Tesseract command-line output formats](https://tesseract-ocr.github.io/tessdoc/Command-Line-Usage.html).
