# Hugging Face repository acquisition

V3 a26 can resolve a repository revision, enumerate its paginated file tree, download selected original files, and check their source hashes. This uses the v3 durable file queue; it does not require the Hugging Face Python client or execute repository code.

```sh
.venv/bin/magic-scraper harvest-hub --spec examples/hub-mnist.json --out runs/mnist
```

Repeat the command and output directory to resume. MCP exposes `harvest_hub_repository(request, output_dir)`. Dataset, model, and Space repository URL forms are supported; the live verification uses the public MNIST dataset.

## Source and selection

```json
{
  "repo_id": "ylecun/mnist",
  "repo_type": "dataset",
  "revision": "main",
  "include": ["*"],
  "exclude": [],
  "page_size": 1000,
  "max_pages_per_run": 20,
  "max_files_per_run": 100,
  "max_requests": 1000,
  "max_total_bytes": 1073741824,
  "max_output_bytes": 10737418240
}
```

The first API observation resolves `revision` to a full 40-character commit ID. Every later tree and file URL uses that ID. Resume uses the saved commit even if `main` has moved. To collect a newer revision, use a new output directory. A changed repository, revision request, selection, profile identity, or HTML policy also requires a new generation.

`include` and `exclude` are case-sensitive Python `fnmatchcase` patterns over full repository paths. They are not gitignore rules; `*` can match `/`. `include: ["*"]` selects all advertised files, including dotfiles. Directory entries are preserved in the inventory. With `require_files: true` (the default), a selection matching no files is explicitly unfinished. Set it to false only when an empty selection is intended.

`hub_url` defaults to `https://huggingface.co` and accepts an origin for compatible hosted services or local fixtures. `repo_type` is `dataset`, `model`, or `space`. Remote data is treated as data: no dataset scripts, pickles, model code, or Space applications are executed.

## Inventory and integrity

The runner follows the API's `Link: rel="next"` pagination to a terminal page. Each page and its entries commit together in SQLite. It rejects pagination loops, duplicate paths, malformed metadata, path traversal, unrecognized object types/hashes, and next links that leave the exact pinned tree. Body caches are cleared after each page.

After the file queue finishes, a second paginated tree pass must match every normalized path and content metadata entry. The comparison includes unselected entries, so filters do not hide an observed repository-tree inconsistency. Completed local reuse validates checkpoint chains, inventory seals, the file manifest, payload receipts, and source hashes again with zero remote requests.

| File representation | Acceptance check |
|---|---|
| Ordinary Git file | Git SHA-1 over `blob <byte-length>\0` followed by the file bytes, compared with the tree's Git object ID. |
| LFS/Xet-backed file with LFS metadata | Full payload SHA-256 compared with `lfs.oid`, plus advertised size. |
| Xet metadata | Retained separately. `xetHash` is not treated as the raw file SHA-256. An independent LFS checksum is required for this bridge download contract. |

Checks are streamed. A large ordinary Git file is not read wholly into Python memory for hashing. The generic file queue also verifies local SHA-256 receipts and expected sizes. A valid local checksum alone is insufficient when it disagrees with the source's content hash. Failed files and mismatched metadata remain on disk and are never labeled accepted. Git SHA-256 repositories and other unidentified hash formats are currently unsupported.

Coverage means the selected files advertised by matching paginated API trees at the saved commit. The runner does not reconstruct the Git commit/tree object graph, recover unadvertised/deleted content, or prove independent publisher authenticity. It does not decode Parquet rows; byte acquisition and record extraction are separate stages.

## CDN delivery and access

Large files can redirect from the Hub to signed delivery URLs. For the official Hub, V3 recognizes these exact anonymous delivery hosts:

- `cas-bridge.xethub.hf.co`, documented by Hugging Face's Xet migration article.
- `us.aws.cdn.hf.co`, observed directly in the live Hub resolve response during a15 verification.

Additional delivery hosts require explicit `anonymous_redirect_hosts` entries. The downloader uses a separate HTTP client and cookie jar for those redirects. Source-profile cookies, authorization headers, and other credentials are never copied into that client. Normal scope, private-address, robots, cooldown, and redirect-count checks still apply. HTTPS is required for this exception unless `allow_private` is explicitly enabled for development.

Download receipts retain `last_redirect_origin`, including when scope blocks the redirect, so an unfamiliar delivery host can be diagnosed without exposing its signed query string.

The stable queue identity is the commit-pinned Hub resolve URL. If a signed delivery URL changes on resume, a matching byte-range validator and a pinned expected SHA-256 permit the new anonymous delivery URL; the final full checksum must still match. Without that source checksum, the existing redirect-change rejection remains in force.

`access_profile` and `profiles_dir` use the existing v3 session workflow. Gated or private repositories require working source access. Scoped native profiles and declared verified renewal are described below. Legacy origin profiles retain their existing behavior. Profile origin grants remain unchanged by anonymous CDN access.


## Scoped repository credentials and verified renewal — a26

Prepare a profile by observing and independently probing the exact revision-resolution read, `/api/{repo_type}s/{repo_id}/revision/{revision}?expand=sha`. `SessionProbe(response_kind="object")` can verify its `sha` field. `access_binding` can pin the returned opaque reference; otherwise a scoped profile's exact matching binding is selected. A different repository's binding is rejected before a request. Arbitrary same-host token reuse remains disabled.

```sh
.venv/bin/magic-scraper prepare-session \
  'https://huggingface.co/api/datasets/ylecun/mnist/revision/main?expand=sha' \
  --profile hub-mnist --ready-selector body --ignore-robots \
  --probes examples/session-probes-hub-mnist.json
.venv/bin/magic-scraper harvest-hub \
  --spec examples/hub-mnist-scoped.json --out runs/mnist-scoped
```

This runnable public example downloads the README and test Parquet file. It exercises scoped selection without needing a private token. Use the actual browser login/preparation URL and matching revision probe for protected repositories.

The native builder validates every restored and observed tree URL against the pinned repository/commit before registering an exact read. Selected file entries produce `native_read` descriptors sealed with a private per-profile HMAC key. The descriptor binds profile identity, source operation, repository, requested revision, pinned commit, file path, size and published content hashes. Header values and the signing key never enter the manifest. Editing or substituting a descriptor fails before network access; the file queue and transfer receipt retain its immutable identity. Missing descriptors keep the older serialization and transfer identity.

Same-origin cache redirects must name the exact repository, commit and file and carry the advertised content hash. Other source-origin redirects stop. External delivery requires an explicit anonymous host grant (including the two defaults above) and uses a separate client without source cookies/headers. A 401/403 for a signed CDN URL does not trigger a browser session repair or persist an origin-wide authentication gate; an explicit file retry resolves a fresh signed URL. Challenge and Retry-After handling remain separate.

`HubRequest.session_repair` accepts a `PrepareSessionRequest` with the same scoped profile/host policy and a matching revision probe. `max_session_repairs` accepts 0–3, default one. Source authentication failures during listing or file transfers release leases, verify renewal, and resume the same pinned inventory/files. Request, response-byte, tree-page, file-attempt and time budgets are shared across attempts and preparation. Range validators, committed bytes and source hashes still apply. Renewed headers do not change descriptor seals. A failed probe preserves saved credential material; renewal cannot change the checkpoint's profile or source binding. Unrelated scoped failures and origin cooldowns remain intact, including during `retry_failed`.

`report.json` records invocation repair receipts and combined costs. `hub-session-repair.json` retains the latest 20 attempts and remains unchanged during completed reuse. Hub `native_access.phase_requests` counts revision/tree requests; individual download receipts retain file/cache phase counts. Profiles and signing keys remain private plaintext JSON under existing filesystem permissions, not encrypted vault storage. These seals protect descriptor integrity within that local trust model; they do not prove a remote account's identity or publisher authenticity.

Changing an established native binding requires a new destination. Older public/legacy jobs retain zero-request reuse under their unchanged access contract; migrating an old job to a newly selected scoped Hub binding also requires a new destination. This milestone does not add a paid access provider, secret-manager login, native Xet transfer engine or CAPTCHA solver.

## Budgets and artifacts

All [file queue options](FILES.md) apply, including per-file size, cumulative payload storage, files attempted per run, and shared request/byte/time bounds. Hub-specific bounds are:

- `page_size`: requested API page size, 1–1,000; it is not a completeness guarantee.
- `max_pages_per_run`: total tree pages across both passes in this invocation.
- `max_tree_pages`: maximum pages in either inventory pass.
- `max_entries`: maximum entries in either inventory pass, including directories.
- `max_inventory_bytes`: normalized entry-body bytes in either pass; SQLite/index overhead is additional.
- `max_response_bytes`: maximum retained API response size.

Execution bounds can increase on resume. A stopped run retains its cursor and files. Per-run byte accounting covers counted file chunks and retained response metadata, not all wire traffic. Local checkpoint/file validation and artifact export are outside the network deadline. Source-hash checking has a local validation deadline; if it expires, the next run repeats that local pass. It does not silently reuse a previous acceptance result.

Output contains:

- `hub.sqlite3`: pinned source contract, page chains, entry seals, continuation cursors, and access state.
- `inventory.jsonl`: every normalized initial entry and its selection flag.
- `manifest.jsonl`: every selected file, expected size/checksum, and repository/path provenance.
- `downloads/`: the durable file queue, safe hashed payload paths, full transfer catalog, and receipts.
- `content-verification.jsonl`: each selected path, hash algorithm, expected/actual source hash, and match result.
- `report.json`: current acceptance, counts, coverage, per-run costs, and artifact paths.

Files retain their original repository paths in metadata; they are not materialized into a runnable checkout. Outputs are private local plaintext. Transfers remain sequential, using ordinary HTTP bridge downloads rather than native Xet chunk deduplication/concurrency. Repository buckets, related datasets and external data referenced only by dataset scripts remain separate work. A27’s [automatic acquisition workflow](ACQUISITION.md) now recognizes repository links and connects these queues to Parquet/PDF extraction.

## Primary evidence

[Hub OpenAPI](https://huggingface.co/.well-known/openapi.json), [SDK tree/revision contracts](https://github.com/huggingface/huggingface_hub/blob/main/src/huggingface_hub/hf_api.py), [SDK pagination](https://github.com/huggingface/huggingface_hub/blob/main/src/huggingface_hub/utils/_pagination.py), [SDK checksum verification](https://github.com/huggingface/huggingface_hub/blob/main/src/huggingface_hub/utils/_verification.py), and [the Xet bridge explanation](https://huggingface.co/blog/migrating-the-hub-to-xet) informed the implementation. V3 uses its own existing durable storage and streaming download contracts; no upstream implementation or dependency was copied into the package.
