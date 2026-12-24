# PDF previews and Tableau coverage

In a PDF extraction request, `"retain_previews": false` suppresses retained page-preview PNGs. Native-only pages with `"tables": "off"` and no OCR need skip rasterization. OCR and table processing still retain their working-image requirements and pixel safeguards. The default remains true and is omitted from serialization, preserving existing request/checkpoint identities. False creates a distinct extraction generation. It does not remove the acquired original, native text, table observations, image evidence or source receipts.

```json
{"source_dir": "/absolute/acquired-files", "retain_previews": false, "ocr": "auto", "tables": "off"}
```

Save this request as a spec and use `extract-documents --spec FILE --out DIR`, or pass it to the existing `extract_pdf_documents` MCP tool. Existing acquisition `documents` policy accepts the same option. A six-page native-text fixture retained identical text while removing 1,300,366 bytes of stored previews. Required real scanned OCR and Docling table tests pass.

`audit-tableau` reads saved metadata locally and makes no network requests:

```sh
magic-scraper audit-tableau --inventory /absolute/tableau-inventory.json \
  --field-profile /absolute/tableau-field-profile.json \
  --collection-report /absolute/job.json \
  --required-field County --required-field NaicsCode5 --out /absolute/coverage.json
```

The report preserves source captions, field IDs, aggregation hints and artifact hashes. It distinguishes returned columns, filter-context-only attributes, unavailable interfaces and partition candidates. It omits raw domain/selection values, retains context hashes, and does not establish record/field completeness or equivalent selections from metadata alone. A viable default domain still requires a relevant-domain/selection probe before partitioning. It does not merge records or issue collection requests.

File inputs default to at most 64 MiB each; parsed JSON has explicit node/depth/text and entity bounds. Duplicate keys, nonfinite numbers, malformed wrappers, contradictory profile counts and output-over-input writes are rejected. The output is atomically written with private 0600 permissions. The report exposes applied bounds; these are logical safeguards, not a hard process-memory sandbox.

Python APIs are `tableau_coverage.audit_tableau(...)` and `tableau_coverage_files.run_audit(...)`. The audit command adds no MCP tool or dependency. See [the payload/Tableau/PDF strategy](PAYLOAD-TABLEAU-PDF.md) for the measured direct-HTTP experiment and remaining export differences.
