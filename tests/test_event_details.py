"""Static event identity must not manufacture a ticket offer."""

import pytest
from bs4 import BeautifulSoup

from magic_scraper.page_events import event_details
from magic_scraper.page_extract import extract_html
from magic_scraper.page_sniper import apply_sniper_schema, parse_want_schema


URL = "https://tickets.test/shows/summer"
HTML = """
<html><head>
<link rel="canonical" href="/shows/summer">
<meta property="og:url" content="https://tickets.test/shows/summer">
<meta property="og:image" content="/art/st-007_cover.jpg">
<script type="application/ld+json">null</script>
<script>
 // Page configuration
 window.current = {format: "stream", EventoId: "ST-007"};
</script>
</head><body>
<main><h1>Summer <em>Sessions</em></h1><address>Park Hall</address>
<img alt=" Summer Sessions Park Hall " src="/shows/st-007.large.webp">
<a href="#calendar">Buy tickets</a></main>
<script>var times = {}; const eventIdDetail = 'ST-007';
const labels = {soldOut: "Sold out", price: "Total price"};</script>
</body></html>
"""


def extract(html):
    return event_details(BeautifulSoup(html, "lxml"), URL)


def test_event_reference_is_separate_from_product_and_ticket_fields():
    details = extract(HTML)
    assert details == {"event_reference": "ST-007", "name": "Summer Sessions", "venue": "Park Hall"}
    sections = extract_html(HTML, URL, (None, {}, None)).sections
    assert sections["event_details"] == [details]
    want = parse_want_schema(["sku", "price", "availability"])
    report = apply_sniper_schema(sections, want, method="", kind="html")
    assert not sections.get("records")
    assert set(report["missing_fields"]) == set(want)


@pytest.mark.parametrize(
    "old,new",
    [
        ("const eventIdDetail", "// const eventIdDetail"),
        ("'ST-007'", "'ST-008'"),
        ('EventoId: "ST-007"', 'eventId: "ST-007" + suffix'),
        ('EventoId: "ST-007"', 'eventId: "ST-007", ...changes'),
        ("var times = {};", "let eventId = 'SECOND';"),
        ("var times = {};", "showRelated();"),
        ("st-007_cover", "st-0079_cover"),
        ("st-007.large", "other.large"),
        ("<img", "<img hidden"),
        ("<img", '<img class="related"'),
        ("<address>Park Hall", "<address>East Hall"),
        ("<h1>", "<h1>Another event</h1><h1>"),
        ("</main>", "</main><main>Another show</main>"),
        ('href="/shows/summer"', 'href="/shows/winter"'),
        ('property="og:url" content="https://tickets.test', 'property="og:url" content="https://other.test'),
    ],
)
def test_incomplete_or_conflicting_identity_is_ignored(old, new):
    assert extract(HTML.replace(old, new)) == {}
