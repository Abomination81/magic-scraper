"""Translate HTML cells into bounded logical columns before assigning record keys."""

from __future__ import annotations

import re
from collections import defaultdict
from .urls import normalize_url, safe_url


def text_of(node):
    return " ".join(node.stripped_strings) if node else ""


def tabular(headers, rows):
    """Never silently overwrite duplicate names or extra cells."""
    columns, used, suffixes = [], set(), {}
    for row in rows:
        while len(columns) < max(len(headers), len(row)):
            i = len(columns)
            name = (headers[i].strip() if i < len(headers) else "") or f"column_{i + 1}"
            label, suffix = name, suffixes.get(name, 2)
            while label in used:
                label, suffix = f"{name}_{suffix}", suffix + 1
            suffixes[name] = suffix
            columns.append(label)
            used.add(label)
        yield dict(zip(columns, row))


def positive_span(cell, key, maximum):
    raw = cell.get(key, "1")
    if not (raw.isascii() and raw.isdecimal() and len(raw) <= 6):
        return 1
    n = int(raw)
    if n > maximum:
        raise OverflowError
    return n or (maximum if key == "rowspan" else 1)


def expand(rows, *, pairs=False):
    # Carry cells only to the end of their row group. Never allocate a rowspan x colspan rectangle.
    pending, previous, remaining = {}, None, 250_000
    for tr, cells in rows:
        skipped = 0
        if previous is None or previous.parent is not tr.parent:
            pending.clear()
        elif pending:
            # Empty tr elements use up rowspan slots without producing records.
            for sibling in tr.previous_siblings:
                if sibling is previous:
                    break
                if sibling.name == "tr":
                    skipped += 1
        previous = tr
        occupied = {i: v for i, (n, v) in pending.items() if n > skipped}
        pending = {i: (n - skipped - 1, v) for i, (n, v) in pending.items() if n > skipped + 1}
        pos = 0
        for cell in cells:
            while pos in occupied:
                pos += 1
            width = positive_span(cell, "colspan", 1024)
            height = positive_span(cell, "rowspan", 65534)
            if pos + width > 1024:
                raise OverflowError
            value = (text_of(cell), cell) if pairs else text_of(cell)
            for i in range(pos, pos + width):
                if i in occupied:
                    raise ValueError("overlapping_spans")
                occupied[i] = value
                if height > 1:
                    pending[i] = (height - 1, value)
            pos += width
        width = max(occupied, default=-1) + 1
        remaining -= width
        if remaining < 0:
            raise OverflowError
        yield [occupied.get(i, ("", None) if pairs else "") for i in range(width)]


def _group_heading(cells, width):
    if len(cells) > 2 or cells[0].name != "th":
        return False
    if width == 2:
        return (
            len(cells) == 1
            and cells[0].get("scope", "").lower() in ("", "rowgroup")
            and positive_span(cells[0], "colspan", 1024) == width
        )
    return width >= 3 and any(c.has_attr("colspan") for c in cells) and not any(text_of(c) for c in cells[1:])


def _add_links(records, anchors, headers):
    # tabular gives short rows a prefix of the longest row's columns.
    columns = list(max(records, key=len))
    reserved = set(headers).union(columns)

    def reserve(stem, suffix=""):
        while stem + suffix in reserved:
            stem += "_url"
        name = stem + suffix
        reserved.add(name)
        return name

    link_fields = {}
    for i in sorted({i for links in anchors for i in links}):
        first = reserve(columns[i] + "_link")
        link_fields[i] = first, reserve(first, "s")
    for record, links in zip(records, anchors):
        for i, urls in links.items():
            first, multiple = link_fields[i]
            record[first] = urls[0]
            if len(urls) > 1:
                record[multiple] = urls


def read_table(table, base=""):
    heads, body, notes = [], [], []
    explicit_header = table.find("thead", recursive=False) is not None
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue
        cells = tr.find_all(["td", "th"], recursive=False)
        if not cells:
            continue
        if tr.parent.name == "tfoot":
            notes.append(text_of(tr))
        elif tr.parent.name == "thead" or (
            not explicit_header
            and not body
            and not (heads and len(cells) == 1 and _group_heading(cells, len(heads[-1][1])))
            and all(c.name == "th" and c.get("scope") != "row" for c in cells)
        ):
            heads.append((tr, cells))
        else:
            body.append((tr, cells))
    # A two-level header may be encoded entirely in td cells, including merged headings.
    if not heads and len(body) >= 4:
        top = next((i for i, (_, cells) in enumerate(body) if any(text_of(c) for c in cells)), None)
        if top is not None and top + 2 < len(body):
            candidate = body[top : top + 2]
            labels, sub = list(expand(candidate))
            if (
                len(labels) >= 3
                and len(sub) == len(labels)
                and len(set(labels)) < len(labels)
                and any(c.has_attr("colspan") for _, cells in candidate for c in cells)
                and all(v and re.search("[a-zA-Z]", v) for v in labels)
                and all(v and re.search("[a-zA-Z]", v) for v in sub)
            ):
                heads = candidate
                body = body[top + 2 :]
    # Formatting alone is ambiguous. Require a change from labels to numeric or linked data.
    if not heads and len(body) >= 3:
        cells = body[0][1]
        if (
            len(cells) >= 2
            and all(len(row) == len(cells) for _, row in body[1:3])
            and all(
                any(c.find("a", href=True) or text_of(c).isdecimal() for c in row) for _, row in body[1:3]
            )
            and all(
                c.name == "td"
                and not c.find(["a", "input", "table"])
                and not c.has_attr("colspan")
                and not c.has_attr("rowspan")
                and (bold := c.find(["b", "strong"])) is not None
                and text_of(bold) == text_of(c)
                and any(ch.isalpha() for ch in text_of(c))
                for c in cells
            )
            and not any(c.find(["b", "strong"]) for _, row in body[1:3] for c in row)
        ):
            heads.append(body.pop(0))
    header_rows = list(expand(heads))
    header_parts = defaultdict(list)
    for row in header_rows:
        for i, value in enumerate(row):
            if len(value) > 80 and header_parts[i] and value.count(" ") > 9:
                if value not in notes:
                    notes.append(value)
                continue
            if value and value not in header_parts[i]:
                header_parts[i].append(value)
    width = max(map(len, header_rows), default=0)
    headers = [" / ".join(header_parts[i]) for i in range(width)]
    groups, group, collected = [], "", []
    dates = sum(bool(re.search(r"\b\d{4}\s+[A-Za-z]{3}\s+\d{1,2}\b", h)) for h in headers) >= 2
    anchors = []
    for (_, cells), entries in zip(body, expand(body, pairs=True)):
        values = [v for v, _ in entries]
        if not any(values) or values in header_rows:
            continue
        if dates and values[0] and not any(values[1:]):
            group = values[0]
            continue
        if _group_heading(cells, width):
            group = values[0]
            continue
        row_links = {}
        if width and base:
            for i, (_, node) in enumerate(entries):
                if node is None or node.has_attr("colspan"):
                    continue
                links = []
                for a in node.find_all("a", href=True, limit=12):
                    href = a["href"].strip()
                    if not href or href.startswith("#"):
                        continue
                    try:
                        target = safe_url(normalize_url(href, base))
                    except ValueError:
                        continue
                    if target not in links:
                        links.append(target)
                if links:
                    row_links[i] = links
        anchors.append(row_links)
        collected.append(values)
        groups.append(group)
    records = list(tabular(headers, collected))
    if any(anchors):
        _add_links(records, anchors, headers)
    if any(groups):
        name = "_group"
        while name in headers:
            name = "_" + name
        for row, label in zip(records, groups):
            row[name] = label
    return records, notes, len(header_rows)


def linked_partitions(tables, sections):
    """Unlabelled tables need a shared, disjoint record link in every row."""
    fields = set.intersection(*({k for k in t["columns"] if k.endswith("_link")} for t in tables))
    for field in sorted(fields):
        urls = [r.get(field) for t in tables for r in sections[t["section"]]]
        if all(urls) and len(set(urls)) == len(urls):
            return True
    return False


def html_tables(soup, page, base=""):
    largest, priority = [], (False, False, False, 0)
    title = " " + " ".join(re.findall(r"\w+", page.title.casefold())) + " "
    grid = (page.sections.get("pagination") or [{}])[0].get("selector")
    for n, table in enumerate(soup.find_all("table", limit=51), 1):
        if n > 50:
            page.warnings.append("table_limit")
            break
        try:
            rows, notes, levels = read_table(table, base)
        except (ValueError, OverflowError):
            page.warnings.append(f"table_{n}_invalid_or_excessive_spans")
            continue
        if not rows:
            continue
        key = f"table_{n}"
        if levels > 1 and len(rows) > 4:
            keys = list(rows[0])
            averages = [
                r
                for r in rows
                if len(keys) >= 2
                and re.fullmatch(r"\d{4}[-–]\d{4}", r.get(keys[0], ""))
                and r.get(keys[0]) == r.get(keys[1])
            ]
            if averages and averages == rows[-len(averages) :] and len(averages) < len(rows):
                page.sections[key + "_summaries"] = averages
                rows = rows[: -len(averages)]
        page.sections[key] = rows
        page.sections.setdefault("tables", []).append(
            {
                "section": key,
                "caption": text_of(table.find("caption", recursive=False))[:500],
                "heading": text_of(table.find_previous(["h2", "h3", "h4"]))[:160],
                "id": table.get("id", "")[:120],
                "rows": len(rows),
                "header_rows": levels,
                "columns": list(rows[0])[:100],
                "notes": notes[:20],
            }
        )
        caption = re.findall(r"\w+", page.sections["tables"][-1]["caption"].casefold())
        # A caption that repeats the page title is stronger evidence than sheer row count.
        matches_title = len(caption) >= 3 and f" {' '.join(caption)} " in title
        rank = (
            grid == "#" + table.get("id", ""),
            matches_title and table.get("role") != "presentation",
            bool(levels) and table.get("role") != "presentation",
            len(rows),
        )
        if rank > priority:
            largest, priority = rows, rank
    tables = page.sections.get("tables", [])
    if not grid and len(tables) > 1:
        labels = [t["caption"] or t["heading"] for t in tables]
        keys = [{k for k in t["columns"] if not k.endswith(("_link", "_links"))} for t in tables]
        if not any(labels) and linked_partitions(tables, page.sections):
            labels = [t["section"] for t in tables]
        # Retain group labels and the original tables even when their column layouts agree.
        if (
            all(labels)
            and len(set(labels)) == len(labels)
            and all(t["header_rows"] for t in tables)
            and len(set.intersection(*keys)) >= max(4, 0.75 * max(map(len, keys)))
            and not priority[1]
        ):
            merged = []
            for t, label in zip(tables, labels):
                for entry in page.sections[t["section"]]:
                    merged.append(
                        {**entry, "_table_section": label} if "_table_section" not in entry else entry
                    )
            page.sections["combined_tables"] = merged
            return merged
    return largest


def story_rows(soup, base):
    """Story title and discussion metadata occupy separate physical rows on HN-style boards."""
    records = []
    for tr in soup.select("tr.athing[id]"):
        anchor = tr.select_one(".titleline > a[href]")
        if not anchor:
            continue
        try:
            link = safe_url(normalize_url(anchor["href"], base))
        except ValueError:
            continue
        details = tr.find_next_sibling("tr")
        meta = details.select_one(".subtext") if details else None
        entry = {"id": tr["id"], "title": text_of(anchor), "url": link}
        if meta:
            discussion = meta.find("a", href="item?id=" + tr["id"])
            if discussion:
                entry["discussion_url"] = safe_url(normalize_url(discussion["href"], base))
            entry["author"] = text_of(meta.select_one('.hnuser,a[href^="user?id="]')) or None
            entry["age"] = text_of(meta.select_one(".age")) or None
            for key, pattern in (("points", r"(\d+)\s+points?"), ("comments", r"(\d+)\s+comments?")):
                match = re.search(pattern, text_of(meta))
                entry[key] = int(match[1]) if match else None
        records.append(entry)
    return records
