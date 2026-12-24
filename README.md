# Magic Scraper

[![Release](https://img.shields.io/github/v/release/Abomination81/magic-scraper?include_prereleases&color=39ff14&labelColor=000000)](https://github.com/Abomination81/magic-scraper/releases)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-39ff14?labelColor=000000)](https://abomination81.com/magic-scraper/#install)
[![MIT](https://img.shields.io/badge/license-MIT-39ff14?labelColor=000000)](LICENSE)

**Built by [Abomination81](https://abomination81.com/)** · [X @Abomination81](https://x.com/Abomination81) · [GitHub](https://github.com/Abomination81)

[![Magic Scraper. Turn websites into JSON and CSV. Trace each field.](docs/site/magic-scraper.svg)](https://abomination81.com/magic-scraper/)

**Magic Scraper is a local Python web scraper that turns web pages, APIs and documents into JSON and CSV.** Run it from your terminal or connect an AI assistant through the Model Context Protocol (MCP).

Collect a catalog across multiple pages, check which rows are missing prices and pick up where a run stopped. For a product like the mug below, you can trace the price to the exact offer and see why the SKU still starts with two zeros.

**[Inspect the example](https://abomination81.com/magic-scraper/)** · [Install](#try-it-offline) · [Download v3 alpha](https://github.com/Abomination81/magic-scraper/releases) · [CLI guide](docs/CLI.md) · [MCP setup](#use-mcp) · [Documentation](docs/README.md)

## Try it offline

With **Python 3.11+** and Git installed, run these commands in a terminal. The example reads a [saved product page](examples/fixtures/demo_product.html). It needs no browser, API key, or network access after installation.

```sh
git clone https://github.com/Abomination81/magic-scraper.git
cd magic-scraper
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
python -m examples.offline_demo
```

On Windows, use `py -3.12 -m venv .venv` and `.venv\Scripts\Activate.ps1` in PowerShell, then run the same two Python commands.

```text
Field           Value           Source
name            Tidepool Mug    open_graph
sku             00427           visible
price           18.50           microdata
price_currency  USD             microdata
availability    InStock         visible

0 HTTP requests | Record and evidence checksums verified
```

The SKU keeps its leading zeros. The price and currency come from the same offer. The [example](examples/offline_demo.py) reads the record and its evidence back from disk and checks both files. A checksum confirms the saved data is intact. A merchant reference can independently check the offer.

## Scrape a listing

This example makes live requests to a practice site. It reads up to two pages, checks each row for an author, and publishes a folder containing JSON and CSV under `runs/quotes`.

```sh
magic-scraper scrape https://quotes.toscrape.com/ \
  --render off --max-pages 2 \
  --row '.quote' --field 'quote=.text' --field 'author=.author' \
  --next-selector 'li.next a' --required author --out runs/quotes
```

Read `stop`, `coverage` and `warnings` before treating the result as complete. A `page_limit` stop means the chosen budget ended the crawl. Add `--strict` to hold uncertain results for review before export.

Strict holds still apply when you reopen a run. You can inspect held rows in `review_records`. For large exports, the writer streams rows and keeps the CSV column names in memory. See [export formats](docs/KEYCHAIN.md#export-saved-results) for nested fields.

To inspect the saved rows offline, replace `RUN_ID` with the returned `run_id`.

```sh
magic-scraper read RUN_ID --section records --limit 5 --verify-full
```

## Choose a workflow

| Task | Start here |
| --- | --- |
| Read a dynamic page | [Install Chromium](docs/CLI.md#browser-rendering) and use `scrape --render always` |
| Check the product, variant and price | [Product review](docs/PRODUCTS.md) |
| Map a site and inspect the APIs it uses | [Discovery](docs/CLI.md#map-a-site-and-discover-apis) |
| Collect a paginated API or resume a file download | [API collection](docs/COLLECTION.md) · [Files](docs/FILES.md) |
| Follow links across APIs, documents and downloads | [Resumable acquisition](docs/ACQUISITION.md) |
| Investigate an incomplete run | [Diagnostics and replay](docs/CLI.md#inspect-a-stopped-run) |

## Use MCP

Point a local MCP client at the installed `magic-scraper-mcp` executable. Use its absolute path if the client runs outside your virtual environment. The server communicates over standard input and output.

```json
{
  "mcpServers": {
    "magic-scraper": {
      "command": "magic-scraper-mcp",
      "args": ["--compact"]
    }
  }
}
```

The [compact server](docs/KEYCHAIN.md) exposes seven tools. Start with `scrape` for a page or `collect_site` for a collection. Use `find_tools` to inspect specialists on demand. The [full configuration](examples/mcp-v3.json) exposes them directly.

## Data and access

Use sources you have permission to read. A site can return a login prompt, rate limit or different product even with HTTP 200. Magic Scraper reports what it observed within the requested scope. Keep saved pages, profiles and exports private. See [local storage and security](SECURITY.md).

## Development

[Set up the tests](CONTRIBUTING.md) · [Browse examples](examples/) · [Report a security issue](SECURITY.md#reporting-a-vulnerability)

Magic Scraper is available under the [MIT License](LICENSE). Optional dependencies and external datasets have their own terms.
