"""Hand-authored HTTP bodies and independently specified compact records."""

from dataclasses import dataclass, field
from typing import Any

ORIGIN = "https://bench.test"
HTML = "text/html"
JSON = "application/json"
XML = "application/xml"
CSV = "text/csv"
TSV = "text/tab-separated-values"
LINES = "application/x-ndjson"


@dataclass(frozen=True)
class Page:
    body: str
    headers: dict[str, str]


@dataclass(frozen=True)
class Case:
    name: str
    group: str
    pages: dict[str, Page]
    expected: list[dict[str, Any]]
    options: dict[str, Any]
    strict_options: dict[str, Any] = field(default_factory=dict)


def rows(columns, *values):
    return [dict(zip(columns.split(), row, strict=True)) for row in values]


def case(name, group, mime, source, expected, *, strict_options=None, **options):
    if isinstance(source, str):
        source = {"/" + name: source}
    pages = {}
    for path, value in source.items():
        body, headers = (value, {}) if isinstance(value, str) else value
        pages[path] = Page(body, {"content-type": mime + "; charset=utf-8", **headers})
    return Case(name, group, pages, expected, options, strict_options or {})


def css(name, body, row, fields, expected, **options):
    return case(name, "css", HTML, body, expected, row=row, fields=fields, **options)


def table(name, body, expected):
    return case(name, "table", HTML, body, expected)


def state(name, body, expected, **options):
    return case(name, "embedded", HTML, body, expected, **options)


def api(name, body, expected, **options):
    return case(name, "json", JSON, body, expected, **options)


def xml(name, body, expected):
    return case(name, "xml", XML, body, expected)


def file(name, mime, body, expected, **options):
    return case(name, "file", mime, body, expected, **options)


def paged(name, mime, pages, expected, **options):
    return case(name, "pagination", mime, pages, expected, **options)


CASES = [
    css(
        "chamber-directory",
        """
        <nav><a>Join us</a></nav><main>
        <article data-member="B12"><h2>Bay &amp; Pine</h2><address>5 Market St</address><a href="/bay">Site</a></article>
        <article data-member="A04"><h2>Renée's Café</h2><address>1 Elm Rd</address><a href="/cafe">Site</a></article>
        <article class="promo"><h2>Advertise</h2></article></main>""",
        "main article[data-member]",
        {"id": "::attr(data-member)", "name": "h2", "address": "address", "site": "a::attr(href)"},
        rows(
            "id name address site",
            ("B12", "Bay & Pine", "5 Market St", "https://bench.test/bay"),
            ("A04", "Renée's Café", "1 Elm Rd", "https://bench.test/cafe"),
        ),
    ),
    css(
        "agency-contacts",
        """
        <dl><div><dt>Clerk<dd><a href="tel:5550102">555 0102</a></div>
        <div><dt>Zoning<dd><a href="tel:5550151">555 0151</a></div></dl>""",
        "dl > div",
        {"office": "dt", "phone": "a[href^=tel]"},
        rows("office phone", ("Clerk", "555 0102"), ("Zoning", "555 0151")),
    ),
    css(
        "shoe-variants",
        """
        <ul id="sizes"><li data-sku="TE-8"><span>Teal</span><small>8</small><del>$49</del><ins>$42</ins></li>
        <li data-sku="BK-9"><span>Black</span><small>9</small><ins>$51</ins></li>
        <li hidden data-sku="OLD">Discontinued</li></ul>""",
        "#sizes li",
        {"sku": "::attr(data-sku)", "color": "span", "size": "small", "price": "ins"},
        rows("sku color size price", ("TE-8", "Teal", "8", "$42"), ("BK-9", "Black", "9", "$51")),
    ),
    css(
        "museum-posters",
        """
        <base href="/archive/"><figure><img data-src="red.jpg" alt="Red Kite"><figcaption>1902</figcaption></figure>
        <figure><img data-src="../ink.png" alt="Ink"><figcaption>1920</figcaption></figure>""",
        "figure",
        {"title": "img::attr(alt)", "image": "img::attr(data-src)", "year": "figcaption"},
        rows(
            "title image year",
            ("Red Kite", "https://bench.test/archive/red.jpg", "1902"),
            ("Ink", "https://bench.test/ink.png", "1920"),
        ),
    ),
    css(
        "city-news",
        """
        <section aria-label="Local"><article><time datetime="2025-05-02">Friday</time><h3>Bus <em>fares</em> drop</h3>
        <div class="by">A. Tan</div></article><article><time datetime="2025-05-01">Thursday</time>
        <h3>Port closes</h3><div class="by">R. Kim</div></article></section><aside><article>Sports</article></aside>""",
        "[aria-label=Local] article",
        {"title": "h3::text", "date": "time::attr(datetime)", "author": ".by"},
        rows(
            "title date author",
            ("Bus fares drop", "2025-05-02", "A. Tan"),
            ("Port closes", "2025-05-01", "R. Kim"),
        ),
    ),
    css(
        "open-positions",
        """
        <div role="list"><section role="listitem"><a class="job" href="/jobs/qa">QA lead</a>
        <span class="location">Hybrid</span></section><section role="listitem"><a class="job" href="/jobs/ops">Ops</a>
        <span class="location">Boise</span></section></div>""",
        "[role=listitem]",
        {"role": "a.job", "location": ".location", "url": "a.job::attr(href)"},
        rows(
            "role location url",
            ("QA lead", "Hybrid", "https://bench.test/jobs/qa"),
            ("Ops", "Boise", "https://bench.test/jobs/ops"),
        ),
    ),
    css(
        "library-holds",
        """
        <table><tr><th>Book<th>Branch<th>Wait
        <tr class="book"><td>Dune<td>East<td>3 weeks
        <tr class="note"><td colspan="3">Renew online
        <tr class="book"><td>Emma<td>West<td>Ready</table>""",
        "tr.book",
        {"book": "td:first-child", "wait": "td:last-child"},
        rows("book wait", ("Dune", "3 weeks"), ("Emma", "Ready")),
    ),
    css(
        "menu-specials",
        """
        <div class="menu"><p><b>Soup</b> <span>€5</span><i>Vegan</i></p>
        <p><b>Trout</b> <span>€14</span></p></div>""",
        ".menu p",
        {"dish": "b", "price": "span", "diet": "i"},
        rows("dish price diet", ("Soup", "€5", "Vegan"), ("Trout", "€14", None)),
        strict_options={"nullable_fields": ["diet"]},
    ),
    css(
        "single-listing",
        """
        <head><meta property="og:title" content="Lakeside Cabin"></head>
        <body><main><h1>Weekend stay</h1><strong data-rate="135.95">$136</strong>
        <span class="capacity">4 guests</span></main></body>""",
        "",
        {
            "name": 'meta[property="og:title"]::attr(content)',
            "rate": "strong::attr(data-rate)",
            "capacity": ".capacity",
        },
        rows("name rate capacity", ("Lakeside Cabin", "135.95", "4 guests")),
    ),
    css(
        "service-alerts",
        """
        <ul><li class="alert active">Line <b>3</b> delayed</li><li class="alert expired">Old notice</li>
        <li class="alert active">Tunnel closed</li></ul>""",
        "li.alert:not(.expired)",
        {},
        rows("text", ("Line 3 delayed",), ("Tunnel closed",)),
    ),
    css(
        "course-catalog",
        """
        <section><details open><summary>ECON 101</summary><div><b>Intro to markets</b></div>
        <p>Credits: <span>4</span></p></details><details><summary>HIST 240</summary>
        <div><b>Local history</b></div><p>Credits: <span>3</span></p></details></section>""",
        "details",
        {"code": "summary", "course": "div > b", "credits": "p span"},
        rows(
            "code course credits", ("ECON 101", "Intro to markets", "4"), ("HIST 240", "Local history", "3")
        ),
    ),
    css(
        "event-tickets",
        """
        <div class="gig sold-out" data-show="Night"><time>20:00</time></div>
        <div class="gig available" data-show="Matinée"><time>14:00</time></div>""",
        ".gig",
        {"show": "::attr(data-show)", "state": "::attr(class)", "time": "time"},
        rows("show state time", ("Night", "gig sold-out", "20:00"), ("Matinée", "gig available", "14:00")),
    ),
    css(
        "plant-nursery",
        """
        <div itemscope><h4 itemprop="name">Fern</h4><meta itemprop="price" content="8.20"><p>Pot included</p></div>
        <div itemscope><h4 itemprop="name">Sage</h4><meta itemprop="price" content="3.75"></div>""",
        "[itemscope]",
        {"plant": "[itemprop=name]", "usd": "[itemprop=price]::attr(content)"},
        rows("plant usd", ("Fern", "8.20"), ("Sage", "3.75")),
    ),
    css(
        "planning-reports",
        """
        <main><a href="map.pdf" download="Zone Map">Map</a><a href="/docs/rules.pdf" download="Rules">Code</a>
        <a href="map.jpg">Thumbnail</a></main>""",
        'a[href$=".pdf"]',
        {"label": "::attr(download)", "pdf": "::attr(href)"},
        rows(
            "label pdf",
            ("Zone Map", "https://bench.test/map.pdf"),
            ("Rules", "https://bench.test/docs/rules.pdf"),
        ),
    ),
    css(
        "real-estate",
        """
        <ol><li><address>21 Vine St</address><p><s>$320k</s><strong>$300k</strong></p><small>2 bd</small></li>
        <li style="display: none"><address>Off market</address></li>
        <li><address>15 Oak Ave</address><p><strong>$445k</strong></p><small>3 bd</small></li></ol>""",
        "ol > li",
        {"address": "address", "price": "p strong", "rooms": "small"},
        rows("address price rooms", ("21 Vine St", "$300k", "2 bd"), ("15 Oak Ave", "$445k", "3 bd")),
    ),
    css(
        "sports-scores",
        """
        <div class="match"><span>Foxes</span><b>2–0</b><span>Owls</span></div>
        <div class="match"><span>Reds</span><b>1–1</b><span>Jays</span></div>""",
        ".match",
        {"home": "span:first-of-type", "away": "span:last-of-type", "score": "b"},
        rows("home away score", ("Foxes", "Owls", "2–0"), ("Reds", "Jays", "1–1")),
    ),
    css(
        "public-notices",
        """
        <div id="board"><div lang="es"><h4>Agua</h4><p>Corte temporal</p></div>
        <div lang="ja"><h4>公園</h4><p>休園</p></div></div>""",
        "#board > [lang]",
        {"language": "::attr(lang)", "subject": "h4", "notice": "h4 + p"},
        rows("language subject notice", ("es", "Agua", "Corte temporal"), ("ja", "公園", "休園")),
    ),
    css(
        "supplier-reviews",
        """
        <blockquote cite="urn:review:41"><cite>East Mill</cite><meter max="5" title="4/5"></meter><p>Fast</p></blockquote>
        <blockquote cite="urn:review:42"><cite>Harbor</cite><meter max="5" title="3/5"></meter><p>Fair</p></blockquote>""",
        "blockquote",
        {"vendor": "cite", "rating": "meter::attr(title)", "review": "p"},
        rows("vendor rating review", ("East Mill", "4/5", "Fast"), ("Harbor", "3/5", "Fair")),
    ),
    css(
        "radio-shows",
        """
        <main><section><h2>Wind</h2><audio><source src="/wind.mp3"></audio></section>
        <section><h2>Current</h2><audio><source src="current.ogg"></audio></section></main>""",
        "main section:has(audio)",
        {"name": "h2", "audio": "source::attr(src)"},
        rows(
            "name audio",
            ("Wind", "https://bench.test/wind.mp3"),
            ("Current", "https://bench.test/current.ogg"),
        ),
    ),
    css(
        "color-options",
        """
        <select name="paint"><option selected disabled>Select</option><optgroup label="Gloss">
        <option data-code="RAL1000">Green beige</option><option data-code="RAL1015">Light ivory</option></optgroup></select>""",
        "optgroup option",
        {"code": "::attr(data-code)", "color": "::text"},
        rows("code color", ("RAL1000", "Green beige"), ("RAL1015", "Light ivory")),
    ),
    table(
        "building-permits",
        """<table><thead><tr><th>Permit<th>Work<th>Fee</thead>
        <tbody><tr><td>006<td>Deck<td>$50<tr><td>107<td>Roof<td>$200</tbody>
        <tfoot><tr><td colspan="2">Total<td>$250</tfoot></table>""",
        rows("Permit Work Fee", ("006", "Deck", "$50"), ("107", "Roof", "$200")),
    ),
    table(
        "school-capacity",
        """<table><tr><th>District<th>School<th>Seats
        <tr><td rowspan=2>Lake<td>Apex<td>22<tr><td>Ford<td>10<tr><td>Hill<td>Ridge<td>0</table>""",
        rows("District School Seats", ("Lake", "Apex", "22"), ("Lake", "Ford", "10"), ("Hill", "Ridge", "0")),
    ),
    table(
        "trade-balance",
        """<table><thead><tr><th rowspan=2>Year<th colspan=2>Goods
        <tr><th>In<th>Out</thead><tr><td>2023<td>14<td>5<tr><td>2024<td>18<td>9</table>""",
        [
            {"Year": "2023", "Goods / In": "14", "Goods / Out": "5"},
            {"Year": "2024", "Goods / In": "18", "Goods / Out": "9"},
        ],
    ),
    table(
        "ward-results-implicit-header",
        """<table><tr><th>Race<th>Candidate<th>Votes
        <tr><th colspan=3>Ward A<tr><td>Mayor<td>Park<td>710
        <tr><th colspan=3>Ward B<tr><td>Mayor<td>Diaz<td>605</table>""",
        rows(
            "Race Candidate Votes _group",
            ("Mayor", "Park", "710", "Ward A"),
            ("Mayor", "Diaz", "605", "Ward B"),
        ),
    ),
    table(
        "ward-results",
        """<table><thead><tr><th>Race<th>Candidate<th>Votes</thead><tbody>
        <tr><th colspan=3>Ward A<tr><td>Mayor<td>Park<td>710
        <tr><th colspan=3>Ward B<tr><td>Mayor<td>Diaz<td>605</table>""",
        rows(
            "Race Candidate Votes _group",
            ("Mayor", "Park", "710", "Ward A"),
            ("Mayor", "Diaz", "605", "Ward B"),
        ),
    ),
    table(
        "ferry-times",
        """<table><tr><th>Port<th>Time<th>Time<tr><th scope=row>Key<td>06:30<td>18:30
        <tr><th scope=row>Bay<td>07:15<td>19:15</table>""",
        rows("Port Time Time_2", ("Key", "06:30", "18:30"), ("Bay", "07:15", "19:15")),
    ),
    table(
        "pharmacy-hours",
        """<table><tr><th>Branch<th>Sat<th>Sun<tr><td>Union<td colspan=2>Closed
        <tr><td>Center<td>9–4<td>10–2</table>""",
        rows("Branch Sat Sun", ("Union", "Closed", "Closed"), ("Center", "9–4", "10–2")),
    ),
    table(
        "registered-agents",
        """<table><tr><th>Firm<th>Town<tr><td><a href="/a">A &amp; B</a><td>Perth
        <tr><td><a href="f/2">Axis</a><td>Sydney</table>""",
        rows(
            "Firm Town Firm_link",
            ("A & B", "Perth", "https://bench.test/a"),
            ("Axis", "Sydney", "https://bench.test/f/2"),
        ),
    ),
    table(
        "manual-index",
        """<table><tr><th>Model<th>Docs<tr><td>XJ<td><a href="/en">EN</a> <a href="/fr">FR</a></table>""",
        rows(
            "Model Docs Docs_link Docs_links",
            ("XJ", "EN FR", "https://bench.test/en", ["https://bench.test/en", "https://bench.test/fr"]),
        ),
    ),
    table(
        "zoo-counts",
        """<table><tr><td><b>Animal</b><td><strong>Count</strong>
        <tr><td>Otter<td>7<tr><td>Seal<td>12</table>""",
        rows("Animal Count", ("Otter", "7"), ("Seal", "12")),
    ),
    table(
        "fund-prices",
        """<title>Daily Fund Prices</title><table><tr><th>Menu<tr><td>Home<tr><td>About<tr><td>FAQ</table>
        <table><caption>Daily Fund Prices</caption><tr><th>Fund<th>NAV<tr><td>Small Cap<td>42.70<tr><td>Bond<td>99.9</table>""",
        rows("Fund NAV", ("Small Cap", "42.70"), ("Bond", "99.9")),
    ),
    table(
        "legacy-routes",
        """<table><tr><td>Central<td>Airport<td>32 min
        <tr><td>Depot<td>Stadium<td>14 min</table>""",
        rows("column_1 column_2 column_3", ("Central", "Airport", "32 min"), ("Depot", "Stadium", "14 min")),
    ),
    table(
        "inspection-grades",
        """<table><tr><th>Venue<th>Grade<tr><td>Taco Stop<td>B
        <tr><td colspan=2></td><tr><td>Venue<td>Grade<tr><td>Pasta Bar<td>A</table>""",
        rows("Venue Grade", ("Taco Stop", "B"), ("Pasta Bar", "A")),
    ),
    table(
        "reservoir-levels",
        """<table><tr><th>Basin<th>Dam<th>Level<tbody>
        <tr><td rowspan=0>West<td>Oak<td>83%<tr><td>Elm<td>90%</tbody>
        <tbody><tr><td>South<td>Rock<td>42%</tbody></table>""",
        rows("Basin Dam Level", ("West", "Oak", "83%"), ("West", "Elm", "90%"), ("South", "Rock", "42%")),
    ),
    table(
        "branch-stock",
        """<h2>North</h2><table><tr><th>SKU<th>Qty<th>Cost<th>Aisle<tr><td>H<td>6<td>9<td>D</table>
        <h2>South</h2><table><tr><th>SKU<th>Qty<th>Cost<th>Aisle<tr><td>L<td>4<td>12<td>B</table>""",
        rows(
            "SKU Qty Cost Aisle _table_section", ("H", "6", "9", "D", "North"), ("L", "4", "12", "B", "South")
        ),
    ),
    table(
        "county-budget",
        """<table><tr><td colspan=2>Roads<td colspan=2>Parks
        <tr><td>Plan<td>Spent<td>Plan<td>Spent<tr><td>51<td>41<td>10<td>8<tr><td>42<td>40<td>14<td>12</table>""",
        [
            {"Roads / Plan": "51", "Roads / Spent": "41", "Parks / Plan": "10", "Parks / Spent": "8"},
            {"Roads / Plan": "42", "Roads / Spent": "40", "Parks / Plan": "14", "Parks / Spent": "12"},
        ],
    ),
    table(
        "discussion-board",
        """<table><tr class="athing" id="34"><td class="titleline"><a href="/blog">A test flight</a>
        <tr><td class="subtext">7 points by <a class="hnuser">Mia</a><span class="age">1h</span>
        <a href="item?id=34">3 comments</a></table>""",
        rows(
            "id title url discussion_url author age points comments",
            (
                "34",
                "A test flight",
                "https://bench.test/blog",
                "https://bench.test/item?id=34",
                "Mia",
                "1h",
                7,
                3,
            ),
        ),
    ),
    state(
        "book-metadata",
        """<script type="application/ld+json">
        {"@type":"Book","name":"Waves","author":{"name":"Kay"},"isbn":"0198"}</script><main>Read an excerpt</main>""",
        rows("@type name author isbn", ("Book", "Waves", {"name": "Kay"}, "0198")),
    ),
    state(
        "bakery-graph",
        """<script type="application/ld+json">
        {"@graph":[{"@type":"WebSite","name":"Home"},{"@type":"Bakery","name":"Rise","telephone":"555-0112"},
        {"@type":"BreadcrumbList","name":"Shops"}]}</script>""",
        rows("@type name telephone", ("Bakery", "Rise", "555-0112")),
    ),
    state(
        "concert-calendar",
        """<script type="application/ld+json">[{"@type":"Event","name":"Jazz","startDate":"2026-02-01"},
        {"@type":"Event","name":"Opera","startDate":"2026-04-04"}]</script>""",
        rows("@type name startDate", ("Event", "Jazz", "2026-02-01"), ("Event", "Opera", "2026-04-04")),
    ),
    state(
        "art-auction",
        """<div id="__next"></div><script id="__NEXT_DATA__">
        {"props":{"pageProps":{"lots":[{"lot":17,"bid":80},{"lot":19,"bid":240}]}}}</script>""",
        rows("lot bid", (17, 80), (19, 240)),
    ),
    state(
        "rental-map",
        """<script type="application/json" id="prefs">{"filters":[{"city":"Dover"}]}</script>
        <script type="application/json" id="pins">{"data":[{"lat":1.2,"lng":-3.5},{"lat":2.7,"lng":8.2}]}</script>""",
        rows("lat lng", (1.2, -3.5), (2.7, 8.2)),
    ),
    state(
        "gear-outlet",
        """<table><tr><th>Menu<tr><td>Cart</table>
        <script type="application/json">{"products":[{"name":"Rope","price":"$13.50"},{"name":"Tent","price":"$299.00"}]}</script>""",
        rows("name price price_currency", ("Rope", 13.5, "USD"), ("Tent", 299.0, "USD")),
        want={"name": "text", "price": "currency"},
        normalize=True,
    ),
    state(
        "bus-stops",
        """<script>window.__REACT_QUERY_STATE__ = {"queries":[{"state":{"data":{"items":[
        {"stop":"Bay","line":"Blue"},{"stop":"Park","line":"Gold"}]}}}]};</script>""",
        rows("stop line", ("Bay", "Blue"), ("Park", "Gold")),
    ),
    state(
        "tool-offers",
        """<script type="application/ld+json">
        {"@type":"Product","name":"Drill","offers":[{"sku":"D1","price":90},{"sku":"D2","price":120}]}</script>""",
        rows(
            "@type name offers",
            ("Product", "Drill", [{"sku": "D1", "price": 90}, {"sku": "D2", "price": 120}]),
        ),
    ),
    state(
        "weather-widget",
        """<script type="application/json">{"region":"North","stations":[{"name":"Rain Hill","temp":-6},
        {"name":"South Bank","temp":0}]}</script><script type="application/ld+json">{"@type":"Organization","name":"Sky"}</script>""",
        rows("name temp", ("Rain Hill", -6), ("South Bank", 0)),
    ),
    xml(
        "daily-wire",
        """<rss version="2.0"><channel><title>Metro</title>
        <item><title>Rain &amp; hail</title><link>/rain</link><category>Weather</category><category>City</category></item>
        <item><title>Film wins</title><link>/arts</link><category>Arts</category></item></channel></rss>""",
        rows(
            "title link category",
            ("Rain & hail", "https://bench.test/rain", ["Weather", "City"]),
            ("Film wins", "https://bench.test/arts", "Arts"),
        ),
    ),
    xml(
        "release-atom",
        """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
        <entry><id>urn:v2</id><link href="v2"/><author><name>Nina</name></author><category term="stable"/></entry>
        <entry><id>urn:v3</id><link href="/beta"/><author><name>Jon</name></author><category term="preview"/></entry></feed>""",
        rows(
            "id link author category",
            ("urn:v2", "https://bench.test/v2", "Nina", "stable"),
            ("urn:v3", "https://bench.test/beta", "Jon", "preview"),
        ),
    ),
    xml(
        "pages-map",
        """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <url><loc>https://bench.test/menu</loc><lastmod>2025-08-01</lastmod></url>
        <url><loc>https://bench.test/help</loc><lastmod>2024-03-05</lastmod></url></urlset>""",
        rows(
            "loc lastmod",
            ("https://bench.test/menu", "2025-08-01"),
            ("https://bench.test/help", "2024-03-05"),
        ),
    ),
    xml(
        "map-index",
        """<sitemapindex><sitemap><loc>/books.xml</loc></sitemap><sitemap><loc>/art.xml.gz</loc></sitemap></sitemapindex>""",
        rows("loc", ("https://bench.test/books.xml",), ("https://bench.test/art.xml.gz",)),
    ),
    xml(
        "product-feed",
        """<rss xmlns:g="urn:retail"><channel><item><g:id>TB-R</g:id><g:price>9.50 USD</g:price>
        <g:color>red</g:color></item><item><g:id>TB-G</g:id><g:price>10.00 USD</g:price><g:color>green</g:color></item></channel></rss>""",
        rows("id price color", ("TB-R", "9.50 USD", "red"), ("TB-G", "10.00 USD", "green")),
    ),
    xml(
        "podcast-feed",
        """<rss xmlns:i="urn:podcast"><channel><item><title>Harbor Tales</title>
        <description><![CDATA[<b>Part 1</b>]]></description><i:duration>04:20</i:duration>
        <enclosure url="https://bench.test/a.mp3"/></item></channel></rss>""",
        rows(
            "title description duration enclosure",
            ("Harbor Tales", "<b>Part 1</b>", "04:20", "https://bench.test/a.mp3"),
        ),
    ),
    xml(
        "industry-codes",
        """<registry id="SIC"><record><value>31</value><name>Leather</name><status>Active</status>
        <xref data="S1"/><xref data="S2"/></record><record><value>32</value><name>Stone</name><status>Active</status></record></registry>""",
        [
            {
                "registry": "SIC",
                "value": "31",
                "name": "Leather",
                "status": "Active",
                "references": ["S1", "S2"],
            },
            {"registry": "SIC", "value": "32", "name": "Stone", "status": "Active"},
        ],
    ),
    xml(
        "standards-register",
        """<registry><registry id="fields"><record><name>date</name><description>Calendar <b>day</b></description></record></registry>
        <registry id="files"><record><name>road</name><file>roads.csv</file></record></registry></registry>""",
        [
            {"registry": "fields", "name": "date", "description": "Calendar day"},
            {"registry": "files", "name": "road", "file": "roads.csv"},
        ],
    ),
    xml(
        "exchange-bulletin",
        """<Envelope><Cube><Cube time="2026-01-31">
        <Cube currency="USD" rate="1.10"/><Cube currency="CHF" rate="0.94"/></Cube></Cube></Envelope>""",
        rows("currency rate time", ("USD", "1.10", "2026-01-31"), ("CHF", "0.94", "2026-01-31")),
    ),
    xml(
        "gauges",
        """<network region="SE"><station id="5"><reading id="17" unit="m">2.2</reading>
        <reading id="18" unit="m">2.7</reading></station></network>""",
        rows(
            "id unit #text ancestor_1.id region", ("17", "m", "2.2", "5", "SE"), ("18", "m", "2.7", "5", "SE")
        ),
    ),
    xml(
        "freight",
        """<cargo><manifest carrier="Sea"><box weight="85" mark="L"/></manifest>
        <manifest carrier="Rail"><box weight="120" mark="N"/></manifest><info version="1"/></cargo>""",
        rows("mark weight carrier", ("L", "85", "Sea"), ("N", "120", "Rail")),
    ),
    xml(
        "clinical-index",
        """<index><entry><ref code="K17"/><date date="2026-01-21"/><title>Sleep <i>patterns</i></title></entry>
        <entry><ref code="P9"/><date date="2026-01-28"/><title>Hearing</title></entry></index>""",
        rows("ref date title", ("K17", "2026-01-21", "Sleep patterns"), ("P9", "2026-01-28", "Hearing")),
    ),
    xml(
        "library-catalog",
        """<collection><item><title>Coasts</title><creator>Le</creator><creator>Gray</creator>
        <creator>Fox</creator><edition value="4"/></item></collection>""",
        rows("title creator edition", ("Coasts", ["Le", "Gray", "Fox"], "4")),
    ),
    file(
        "vendors.csv",
        CSV,
        'Firm,County,Active\r\n"East, Inc.",Ada,Y\r\n"Bob ""Ace"" Yu",Lake,N\r\n',
        rows("Firm County Active", ("East, Inc.", "Ada", "Y"), ('Bob "Ace" Yu', "Lake", "N")),
    ),
    file(
        "transcripts.csv",
        CSV,
        'speaker,note\nAna,"First line\nSecond line"\nBo,"OK, go"\n',
        rows("speaker note", ("Ana", "First line\nSecond line"), ("Bo", "OK, go")),
    ),
    file(
        "postal-codes.csv",
        CSV,
        "\ufeff ZIP , Town \n00123,São José\n00545,Málaga\n",
        rows("ZIP Town", ("00123", "São José"), ("00545", "Málaga")),
    ),
    file(
        "lab-samples.csv",
        CSV,
        "ID,pH,pH,pH_2\nB,7,7.2,7.1\nC,6.1,6,6.2",
        rows("ID pH pH_2 pH_2_2", ("B", "7", "7.2", "7.1"), ("C", "6.1", "6", "6.2")),
    ),
    file(
        "housing.csv",
        CSV,
        "tract,,rent\n23A,apt,\n02B,house,1450",
        rows("tract column_2 rent", ("23A", "apt", ""), ("02B", "house", "1450")),
        strict_options={"required_fields": ["tract", "column_2"]},
    ),
    file(
        "ragged-inventory.csv",
        CSV,
        "item,bin\nnails,A,low\nrope\nbolts,C",
        [{"item": "nails", "bin": "A", "column_3": "low"}, {"item": "rope"}, {"item": "bolts", "bin": "C"}],
    ),
    file(
        "language.tsv",
        TSV,
        'code\tlabel\texample\nen\tEnglish\t"Hi\tthere"\nfr\tFrançais\tSalut',
        rows("code label example", ("en", "English", "Hi\tthere"), ("fr", "Français", "Salut")),
    ),
    file(
        "exports",
        "text/plain",
        {"/report?format=csv": "year,revenue\n2023,65\n2024,78"},
        rows("year revenue", ("2023", "65"), ("2024", "78")),
    ),
    file(
        "flight-times",
        "application/octet-stream",
        {
            "/download": (
                "flight\tdepart\nL4\t04:30\nP2\t16:20",
                {"content-disposition": 'attachment; filename="schedule.tsv"'},
            )
        },
        rows("flight depart", ("L4", "04:30"), ("P2", "16:20")),
    ),
    file(
        "meter.ndjson",
        LINES,
        '{"unit":"104","kWh":0}\n\n{"unit":"116","kWh":19.6}\n',
        rows("unit kWh", ("104", 0), ("116", 19.6)),
    ),
    file(
        "dispatch.jsonl",
        "application/octet-stream",
        '{"kind":"arrival","meta":{"dock":3}}\n{"kind":"depart","late":false}',
        [{"kind": "arrival", "meta": {"dock": 3}}, {"kind": "depart", "late": False}],
    ),
    file(
        "readings",
        "text/plain",
        '{"sensor":"A","deg":9}\n{"sensor":"B","deg":4}\n{"sensor":"C","deg":-1}\n',
        rows("sensor deg", ("A", 9), ("B", 4), ("C", -1)),
    ),
    file(
        "admissions.csv",
        CSV,
        'date,visitors,staff\n2024/03/08,"1,012",32\n2024/03/09,980,30',
        rows("date visitors", ("2024-03-08", 1012), ("2024-03-09", 980)),
        want={"date": "date", "visitors": "number"},
        normalize=True,
    ),
    file(
        "ranks.csv",
        CSV,
        "team,wins\nLions,25\nSun,23\nTide,18\nOre,16\nLaw,15\nSalt,13\nFire,8\nBlue,7\nHill,6\nFox,5\nBee,2",
        rows(
            "team wins",
            ("Lions", "25"),
            ("Sun", "23"),
            ("Tide", "18"),
            ("Ore", "16"),
            ("Law", "15"),
            ("Salt", "13"),
            ("Fire", "8"),
            ("Blue", "7"),
            ("Hill", "6"),
            ("Fox", "5"),
            ("Bee", "2"),
        ),
    ),
    api(
        "grocer",
        '[{"sku":"09","price":2.25,"stock":0},{"sku":"11","price":5.0,"stock":15}]',
        rows("sku price stock", ("09", 2.25, 0), ("11", 5.0, 15)),
    ),
    api(
        "subscription-prices",
        """{"items":[
        {"sku":"BASIC","monthly":{"listPrice":15,"salePrice":12},"annual":{"listPrice":150,"salePrice":120}},
        {"sku":"PRO","annual":{"salePrice":240,"listPrice":300},"monthly":{"salePrice":24,"listPrice":30}}
        ]}""",
        rows("sku monthly_sale monthly_list annual_sale", ("BASIC", 12, 15, 120), ("PRO", 24, 30, 240)),
        want=["sku", "monthly_sale", "monthly_list", "annual_sale"],
        field_paths={
            "monthly_sale": "/monthly/salePrice",
            "monthly_list": "/monthly/listPrice",
            "annual_sale": "/annual/salePrice",
        },
    ),
    api(
        "station-status",
        '{"station":"Pond","online":false,"last_report":null,"errors":0}',
        rows("station online last_report errors", ("Pond", False, None, 0)),
        strict_options={"required_fields": ["station", "online", "errors"]},
    ),
    api(
        "park-feature",
        '{"type":"Feature","geometry":{"type":"Point","coordinates":[-86,36]},"properties":{"park":"River"}}',
        rows(
            "type geometry properties",
            ("Feature", {"type": "Point", "coordinates": [-86, 36]}, {"park": "River"}),
        ),
    ),
    api(
        "county-map",
        '{"type":"FeatureCollection","features":[{"type":"Feature","id":"West","properties":{"area":30},"geometry":null},{"type":"Feature","id":"Lake","properties":{"area":70},"geometry":null}]}',
        rows(
            "type id properties geometry",
            ("Feature", "West", {"area": 30}, None),
            ("Feature", "Lake", {"area": 70}, None),
        ),
        strict_options={"required_fields": ["type", "id", "properties"]},
    ),
    api(
        "equity-filings",
        '{"filings":{"recent":{"accessionNumber":["8-A","9-C"],"filingDate":["2024-01-01","2024-02-03"],"primaryDocument":["a.htm","c.htm"],"form":["8-K","10-Q"]},"files":[{"name":"historic"}]}}',
        rows(
            "accessionNumber filingDate primaryDocument form",
            ("8-A", "2024-01-01", "a.htm", "8-K"),
            ("9-C", "2024-02-03", "c.htm", "10-Q"),
        ),
    ),
    api(
        "currency-history",
        '{"base":"EUR","rates":{"2025-06-02":{"USD":1.08,"JPY":160},"2025-06-01":{"USD":1.07,"JPY":158}}}',
        rows(
            "date base rates",
            ("2025-06-01", "EUR", {"USD": 1.07, "JPY": 158}),
            ("2025-06-02", "EUR", {"USD": 1.08, "JPY": 160}),
        ),
    ),
    api(
        "census-definitions",
        '{"variables":{"P01":{"label":"Population","unit":"people"},"H02":{"label":"Homes","unit":"units"}}}',
        rows("variable_key label unit", ("P01", "Population", "people"), ("H02", "Homes", "units")),
    ),
    api(
        "unemployment",
        '{"description":{"unit":"percent"},"months":[{"date":"Jan","value":3.1},{"date":"Feb","value":3.3}],"years":[{"date":"2024","value":3.2}]}',
        rows("date value", ("Jan", 3.1), ("Feb", 3.3)),
    ),
    api(
        "renewables",
        '{"unix_seconds":[1700000000,1700003600],"production_types":[{"name":"wind","data":[9,6]},{"name":"solar","data":[0,3]}]}',
        rows(
            "unix_seconds values",
            (1700000000, {"wind": 9, "solar": 0}),
            (1700003600, {"wind": 6, "solar": 3}),
        ),
    ),
    api(
        "paint-variants",
        '{"product":{"name":"Matte","variants":[{"sku":"M5","size":"5L","color":"Fog"},{"sku":"M1","size":"1L","color":"Sky"}],"reviews":[{"stars":5}]}}',
        rows("sku size color", ("M5", "5L", "Fog"), ("M1", "1L", "Sky")),
        row_path="/product/variants",
    ),
    api(
        "scientific-names",
        '{"taxonomy":{"plant/species":{"~valid":[{"latin":"Acer rubrum","common":"Red maple"},{"latin":"Pinus alba","common":"White pine"}]}}}',
        rows("latin common", ("Acer rubrum", "Red maple"), ("Pinus alba", "White pine")),
        row_path="/taxonomy/plant~1species/~0valid",
    ),
    api(
        "graph-customers",
        '{"data":{"customers":{"edges":[{"node":{"name":"May","orders":3}},{"node":{"name":"Ed","orders":1}}],"pageInfo":{"hasNextPage":false}}}}',
        rows("node", ({"name": "May", "orders": 3},), ({"name": "Ed", "orders": 1},)),
    ),
    api(
        "news-search",
        '{"hits":{"hits":[{"_id":"a","_source":{"title":"School opens"}},{"_id":"b","_source":{"title":"Park renovated"}}]},"suggestions":[{"term":"parks"}]}',
        rows("_id _source", ("a", {"title": "School opens"}), ("b", {"title": "Park renovated"})),
        row_path="/hits/hits",
    ),
    api(
        "bid-packages",
        '{"records":[{"bid":"C4","detail_url":"/c4"},{"bid":"E8","detail_url":"/e8"}],"total":2}',
        rows(
            "bid detail_url detail_url_url",
            ("C4", "/c4", "https://bench.test/c4"),
            ("E8", "/e8", "https://bench.test/e8"),
        ),
    ),
    api(
        "bank-series",
        '[{"page":1,"pages":1,"total":2},[{"country":{"id":"AU"},"value":68},{"country":{"id":"NZ"},"value":49}]]',
        rows("country value", ({"id": "AU"}, 68), ({"id": "NZ"}, 49)),
    ),
    api(
        "permit-facets",
        '{"facets":[{"type":"work","count":2}],"results":[{"number":"L5","renewed":true},{"number":"L6","renewed":false}],"pagination":{"total":"2"}}',
        rows("number renewed", ("L5", True), ("L6", False)),
    ),
    api(
        "search-sections",
        '{"sections":[{"title":"Popular","items":[{"name":"Bread"}]},{"title":"Latest","items":[{"name":"Tea","cost":4},{"name":"Rice","cost":7}]}]}',
        rows("name cost", ("Tea", 4), ("Rice", 7)),
        row_path="/sections/1/items",
    ),
    api(
        "merchant-info",
        '{"items":[{"orgName":"Stone &amp; Co","publishedAt":"May 4, 2025","extra":true},{"orgName":"LL Goods","publishedAt":"2024/12/31"}]}',
        rows("company posted", ("Stone & Co", "2025-05-04"), ("LL Goods", "2024-12-31")),
        want={"company": "text", "posted": "date"},
        strict_options={"field_paths": {"company": "/orgName", "posted": "/publishedAt"}},
        normalize=True,
    ),
    api(
        "inventory-counts",
        '{"warehouse":{"rows":[{"part":"axle","count":"9007199254740993","bin":"west"},{"part":"nut","count":"0","bin":"south"}]}}',
        rows("part count", ("axle", 9007199254740993), ("nut", 0)),
        want={"part": "text", "count": "number"},
    ),
    api(
        "track-index",
        '{"album":"Ballads","tracks":[{"title":"Dream","artists":["Lee","Mo"]},{"title":"River","artists":["Cole"],"live":true}]}',
        [{"title": "Dream", "artists": ["Lee", "Mo"]}, {"title": "River", "artists": ["Cole"], "live": True}],
    ),
    paged(
        "licenses",
        JSON,
        {
            "/licenses": '{"page":1,"pages":3,"total":5,"items":[{"lic":"AZ"},{"lic":"NV"}]}',
            "/licenses?page=2": '{"page":2,"pages":3,"total":5,"items":[{"lic":"CA"},{"lic":"OR"}]}',
            "/licenses?page=3": '{"page":3,"pages":3,"total":5,"items":[{"lic":"WA"}]}',
        },
        rows("lic", ("AZ",), ("NV",), ("CA",), ("OR",), ("WA",)),
    ),
    paged(
        "exhibitions",
        JSON,
        {
            "/exhibits": '{"data":[{"artist":"Wu","floor":1}],"links":{"next":{"href":"?after=Wu"}}}',
            "/exhibits?after=Wu": '{"data":[{"artist":"Zed","floor":2}],"links":{"next":null}}',
        },
        rows("artist floor", ("Wu", 1), ("Zed", 2)),
    ),
    paged(
        "research",
        JSON,
        {
            "/papers": '{"message":{"items":[{"doi":"a"},{"doi":"b"}],"items-per-page":2,"total-results":3,"query":{"start-index":0}}}',
            "/papers?offset=2": '{"message":{"items":[{"doi":"c"}],"items-per-page":2,"total-results":3,"query":{"start-index":2}}}',
        },
        rows("doi", ("a",), ("b",), ("c",)),
    ),
    paged(
        "open-data",
        JSON,
        {
            "/data?rows=1": '{"success":true,"result":{"count":2,"results":[{"topic":"energy","files":8}]}}',
            "/data?rows=1&start=1": '{"success":true,"result":{"count":2,"results":[{"topic":"roads","files":2}]}}',
        },
        rows("topic files", ("energy", 8), ("roads", 2)),
    ),
    paged(
        "tenders",
        JSON,
        {
            "/tenders": ('{"rows":[{"project":"Roof","usd":530}]}', {"link": '</tenders/older>; rel="next"'}),
            "/tenders/older": '{"rows":[{"project":"Fence","usd":90}]}',
        },
        rows("project usd", ("Roof", 530), ("Fence", 90)),
    ),
    paged(
        "fish-survey",
        JSON,
        {
            "/species": '{"results":[{"species":"tuna","n":42}],"meta":{"count":2,"page":1,"per_page":1}}',
            "/species?page=2": '{"results":[{"species":"cod","n":37}],"meta":{"count":2,"page":2,"per_page":1}}',
        },
        rows("species n", ("tuna", 42), ("cod", 37)),
    ),
    paged(
        "parks-feed",
        XML,
        {
            "/feed": '<feed><link rel="next" href="/old"/><entry><title>Trail opens</title><id>n1</id></entry></feed>',
            "/old": "<feed><entry><title>Bridge repair</title><id>o2</id></entry></feed>",
        },
        rows("title id", ("Trail opens", "n1"), ("Bridge repair", "o2")),
    ),
    paged(
        "public-hearings",
        HTML,
        {
            "/agenda": '<table><tr><th>Topic<th>Room<tr><td>Budget<td>3</table><a rel="next" href="/tomorrow">More</a>',
            "/tomorrow": "<table><tr><th>Topic<th>Room<tr><td>Traffic<td>Main</table>",
        },
        rows("Topic Room", ("Budget", "3"), ("Traffic", "Main")),
    ),
    paged(
        "classifieds",
        HTML,
        {
            "/ads": '<article><b>Bike</b><i>$55</i></article><a class="older" href="?before=5">Older</a>',
            "/ads?before=5": "<article><b>Boat</b><i>$620</i></article>",
        },
        rows("title price", ("Bike", "$55"), ("Boat", "$620")),
        row="article",
        fields={"title": "b", "price": "i"},
        next_selector=".older",
    ),
    paged(
        "vacancies",
        HTML,
        {
            "/units": '<ol><li>Loft</li><li>Studio</li></ol><button hx-get="/units/more">Load more</button>',
            "/units/more": "<ol><li>Duplex</li></ol>",
        },
        rows("text", ("Loft",), ("Studio",), ("Duplex",)),
        row="li",
    ),
    paged(
        "road-closures",
        JSON,
        {
            "/roads": '{"data":[{"road":"Elm","lanes":2}],"pagination":{"current_page":1,"limit":1,"total":2}}',
            "/roads?page=2": '{"data":[{"road":"King","lanes":4}],"pagination":{"current_page":2,"limit":1,"total":2}}',
        },
        rows("road lanes", ("Elm", 2), ("King", 4)),
    ),
    paged(
        "journal-cursor",
        JSON,
        {
            "/articles": '{"hitCount":2,"nextCursorMark":"BC","resultList":{"result":[{"ref":"CL","issue":3}]}}',
            "/articles?cursorMark=BC": '{"hitCount":2,"nextCursorMark":"BC","resultList":{"result":[{"ref":"TX","issue":7}]}}',
        },
        rows("ref issue", ("CL", 3), ("TX", 7)),
    ),
    paged(
        "factory-audit",
        CSV,
        {
            "/audit.csv": ("plant,grade\nCentral,B", {"link": '</archive.csv>; rel="next"'}),
            "/archive.csv": "plant,grade\nBay,C\nPoint,A",
        },
        rows("plant grade", ("Central", "B"), ("Bay", "C"), ("Point", "A")),
    ),
]
