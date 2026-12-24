# Contributing

Start with a small example that shows the observed behavior and the expected result. Prefer a synthetic local page, document, API response or checkpoint that other contributors can reproduce.

## Local setup

Use Python 3.11 or newer. These commands use Python 3.12 and an editable install. The lock file constrains the requested dependencies without installing the full document stack.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements-v3.lock -e '.[dev]'
python -m pip check
python -m examples.offline_demo
python -m ruff check .
python -m pytest -q tests/test_package_discovery.py tests/test_release_cli.py \
  tests/test_offline_demo.py tests/test_acquisition_failure.py tests/test_reference_review.py
```

## Tests

The [CI template](.github/ci.yml) defines core and browser environments. To enable GitHub Actions in a fork, place the file at `.github/workflows/ci.yml`. Tests use local fixtures and loopback servers. Do not supply API keys, personal profiles or real merchant data. External integration tests are opt-in. Leave `ABOM81_LIVE` unset and omit `--run-live` for ordinary development.

For browser changes, install Chromium and exercise the MCP process.

```sh
python -m pip install -c requirements-v3.lock -e '.[dev,browser-capture]'
python -m playwright install chromium
python -m pytest -q tests/test_v3.py tests/test_openapi_link_browser.py
python -m examples.mcp_recovery
```

The complete suite imports optional readers during collection. Use a separate Python 3.12 environment for the larger dependency set. The lock includes native libraries, PDF layout, OCR and ML packages. Some integrations also require local model files. Run browser-heavy tests sequentially on constrained machines.

```sh
python -m pip install -r requirements-v3.lock -e .
python -m playwright install chromium
python -m pytest -q
```

To exercise the optional model tests, set `MAGIC_TEST_VISUAL_MODELS` to the directory containing both [PP-OCRv6 models](docs/VISUAL-CAPTURE.md) and `MAGIC_TEST_DOCLING_MODELS` to your [Docling model directory](docs/DOCUMENTS.md#optional-scanned-table-layout). Tests skip those cases when the directories are unset. Keep model weights outside version control.

To repeat the opt-in live suite, use a separate Python 3.12 environment on macOS with `say`, the optional browser binaries and the model caches available. The suite contacts public services and can download models. The audio flow uses a loopback fixture. No paid solving credentials are needed.

```sh
python -m pip install -c requirements-v3.lock -e '.[dev,browsers,captcha,vision]'
python -m pytest tests/test_live.py --run-live -ra
```

Check the skip reasons before reporting a full live pass. Missing optional components and unreachable services can skip individual tests.

## Find the right code

| Change | Start here |
| --- | --- |
| CLI command or options | [CLI dispatch](magic_scraper/cli.py) and [command modules](magic_scraper/commands/) |
| MCP contract | [Compact tools](magic_scraper/keychain.py) and [specialists](magic_scraper/mcp.py) |
| Navigation or page extraction | [Page pipeline](magic_scraper/pages/) and [extraction](magic_scraper/page_extract.py) |
| Product verification | [Offer review](magic_scraper/offer_review.py) and [review tests](tests/test_reference_review.py) |
| Resumable acquisition | [Acquisition](magic_scraper/acquisition.py) and [resource frontier](magic_scraper/frontier.py) |
| Storage | [Paths](magic_scraper/state_paths.py) and [saved results](magic_scraper/keychain_results.py) |

## Before opening a pull request

- State which behavior changed, how you tested it and what remains uncertain.
- Preserve field types, identifiers, request scope and checkpoint compatibility. Test failures and interrupted runs alongside successful ones.
- Keep local captures, `.env` files, profile directories and private data out of the diff. Follow [the security policy](SECURITY.md) for sensitive reports.
- Update the example and guide if the public interface changes. Use the [product review guide](docs/PRODUCTS.md#measure-quality) for accuracy reports.

For packaging changes, build from a clean checkout in a fresh environment. Run the smoke check with the built wheel installed. This checks entry points and packaged files from outside the source tree.

```sh
python -m pip install build
python -m build
python -m pip install dist/*.whl
python -I scripts/check_release.py
```
