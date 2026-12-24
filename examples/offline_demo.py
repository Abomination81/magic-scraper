"""Extract one saved product offline. Run with python -m examples.offline_demo."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory

PAGE = Path(__file__).resolve().parent / "fixtures" / "demo_product.html"


async def main() -> None:
    from magic_scraper.keychain import read_result, run_tool

    # The URL gives the saved page a base for relative links. It is never fetched.
    run = await run_tool(
        "extract_saved_html",
        {"html_file": str(PAGE), "source_url": "https://shop.example/products/tidepool-mug"},
    )
    if run["status"] != "ok":
        reason = run.get("hint") or ", ".join(run.get("warnings", [])) or run["status"]
        raise SystemExit(f"Extraction stopped ({reason})")

    records = await read_result(run["run_id"], section="records", verify_full=True)
    evidence = await read_result(run["run_id"], section="product_evidence", verify_full=True)
    (product,) = records["rows"]
    (sources,) = evidence["rows"]

    print(f"{'Field':<16}{'Value':<16}Source")
    for field in ("name", "sku", "price", "price_currency", "availability"):
        print(f"{field:<16}{product[field]:<16}{sources[field]}")
    print(f"\n{run['requests']} HTTP requests | Record and evidence checksums verified")


if __name__ == "__main__":
    # Magic Scraper chooses its data directory when imported.
    with TemporaryDirectory() as temp:
        if not os.getenv("MAGIC_SCRAPER_DATA_DIR"):
            os.environ["MAGIC_SCRAPER_DATA_DIR"] = temp
        asyncio.run(main())
