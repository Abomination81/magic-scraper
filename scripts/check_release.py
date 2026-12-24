"""Check a clean sdist and its installed wheel without using the source checkout."""

import asyncio
import csv
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import zipfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "fixtures" / "demo_product.html"
PRIVATE = {
    "config.toml",
    ".magic-scraper",
    "memory",
    "runs",
    "legacy",
    "tmp",
    "trajectories.json",
    "product_snapshot_review.json",
    "hcaptcha_challenger_prompt.txt",
}


def check_artifacts():
    dist = ROOT / "dist"
    (sdist,) = dist.glob("*.tar.gz")
    (wheel,) = dist.glob("*.whl")
    with tarfile.open(sdist) as source, zipfile.ZipFile(wheel) as binary:
        sources = {Path(*Path(name).parts[1:]) for name in source.getnames()}
        package = {Path(name) for name in binary.namelist()}
    for path in sources | package:
        if PRIVATE.intersection(path.parts) or path.name.startswith(".env"):
            raise ValueError(f"Private artifact in distribution: {path}")
    for required in ("LICENSE", "README.md", "tests/test_package_discovery.py", "examples/offline_demo.py"):
        if Path(required) not in sources:
            raise ValueError(f"Missing from sdist: {required}")
    required = {"mcp_server.py", "abom81/data/golden_corpus.json"}
    for name in ("magic_scraper", "abom81"):
        required.update(str(path.relative_to(ROOT)) for path in (ROOT / name).rglob("*.py"))
    required.update(str(path.relative_to(ROOT)) for path in (ROOT / "abom81/templates").glob("*.tmpl"))
    missing = required.difference(map(str, package))
    if missing or not any(p.name == "LICENSE" for p in package):
        raise ValueError(f"Incomplete wheel, check license and missing files: {sorted(missing)}")
    print(f"Checked {sdist.name} and {wheel.name}")


def executable(name):
    return str(Path(sys.executable).with_name(name + (".exe" if sys.platform == "win32" else "")))


async def check_install(directory):
    version = importlib.metadata.version("magic-scraper-v3")
    for name in ("magic-scraper", "magic-scraper-mcp"):
        actual = subprocess.check_output(
            [executable(name), "--version"], cwd=directory, text=True, timeout=30
        )
        if actual.strip() != version:
            raise ValueError(f"{name} version differs from distribution metadata")

    params = StdioServerParameters(
        command=executable("magic-scraper-mcp"),
        cwd=directory,
        env={"MAGIC_SCRAPER_DATA_DIR": str(directory / "state")},
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        result = await client.call_tool(
            "run_tool",
            {
                "name": "extract_saved_html",
                "arguments": {"html_file": str(FIXTURE), "source_url": "https://shop.example/mug"},
            },
        )
        if result.isError or result.structuredContent["requests"] != 0:
            raise ValueError("Offline MCP extraction failed")
        run_id = result.structuredContent["run_id"]
        records = await client.call_tool(
            "read_result",
            {"run_id": run_id, "section": "records", "verify_full": True, "output_dir": str(directory)},
        )
        if records.isError:
            raise ValueError("Offline MCP read or export failed")
        (record,) = records.structuredContent["rows"]
        if record["sku"] != "00427" or str(record["price"]) != "18.50":
            raise ValueError("The installed wheel changed the demo offer")
        receipt = records.structuredContent["exported"]
        folder = Path(receipt["export_dir"])
        if folder.parent != directory or set(folder.iterdir()) != {
            Path(receipt["json_path"]),
            Path(receipt["csv_path"]),
        }:
            raise ValueError("The installed wheel did not publish one complete export folder")
        document = json.loads(Path(receipt["json_path"]).read_text(encoding="utf-8"))
        with open(receipt["csv_path"], newline="", encoding="utf-8") as stream:
            (row,) = csv.DictReader(stream)
        if document["records"] != [record] or row["sku"] != "00427" or row["price"] != "18.50":
            raise ValueError("The installed wheel changed an exported offer")
        invalid = await client.call_tool("read_result", {"run_id": run_id, "limti": 1})
        if not invalid.isError:
            raise ValueError("The installed wheel ignored an unknown option")
        print(f"Magic Scraper {version} passed offline MCP extraction, readback and export")


if __name__ == "__main__":
    check_artifacts()
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(asyncio.wait_for(check_install(Path(temp).resolve()), timeout=90))
