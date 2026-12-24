"""Check the local links and CLI examples readers copy from the guides."""

from pathlib import Path
import re
import shlex

from magic_scraper.cli import parser

ROOT = Path(__file__).resolve().parents[1]


def test_document_links_resolve():
    guides = [ROOT / name for name in ("README.md", "CONTRIBUTING.md", "SECURITY.md")]
    guides += [ROOT / "docs/README.md"]
    seen, broken = set(), []
    while guides:
        guide = guides.pop()
        if guide in seen:
            continue
        seen.add(guide)
        for link in re.findall(r"\]\(([^)\s]+)\)", guide.read_text(encoding="utf-8")):
            if "://" in link or link.startswith("mailto:"):
                continue
            name, _, anchor = link.partition("#")
            path = (guide.parent / name).resolve() if name else guide
            if not path.is_relative_to(ROOT) or not path.exists():
                broken.append((guide.name, link))
            elif path.suffix == ".md":
                guides.append(path)
                if anchor:
                    text = path.read_text(encoding="utf-8")
                    headers = re.findall(r"^#{1,6} (.+)$", text, re.MULTILINE)
                    if not any(
                        re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") == anchor for h in headers
                    ):
                        broken.append((guide.name, link))
    assert not broken


def test_cli_examples_parse_without_contacting_a_site():
    cli = parser()
    for name in ("README.md", "docs/CLI.md", "docs/PRODUCTS.md"):
        text = (ROOT / name).read_text(encoding="utf-8").replace("\\\n", " ")
        for line in text.splitlines():
            if line.startswith("magic-scraper "):
                try:
                    cli.parse_args(shlex.split(line)[1:])
                except SystemExit as exc:
                    assert exc.code == 0, f"{name}: {line}"
