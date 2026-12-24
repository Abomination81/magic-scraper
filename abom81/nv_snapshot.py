"""Parse a Nevada SoS filing-history SNAPSHOT document into its complete record.

The snapshot (`POST /EntitySearch/GetSnapShotBusinessFilingHistory {FilingId}`) is the
"Annual List" document behind the filing-history tabs. It is the ONLY place the
registered-agent EMAIL and the full officer roster are exposed — the entity detail page
carries neither. One document holds:

  Business details  name / entity type / jurisdiction / formation + due dates / status /
                    principal + mailing address
  Registered agent  RA type / name / attention / address / EMAIL
  Officers          MANY rows: date / title / name / attention / address
  Shares            class-series / type / share number / value

`parse(html)` returns the whole thing. `to_rows(...)` denormalizes to one row per
officer (each officer is a lead), carrying the business + RA columns onto every row.
"""
from __future__ import annotations

import re
from html import unescape

EMAIL_RX = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]{2,}")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def _cells(tr: str) -> list:
    return [_clean(c) for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, re.S | re.I)]


def _tables(html: str) -> list:
    """Every table as (header_cells, [row_cells...])."""
    out = []
    for t in re.findall(r"<table\b[^>]*>(.*?)</table>", html, re.S | re.I):
        trs = re.findall(r"<tr\b[^>]*>(.*?)</tr>", t, re.S | re.I)
        if not trs:
            continue
        hdr = [c for c in _cells(trs[0]) if c]
        rows = [_cells(tr) for tr in trs[1:]]
        rows = [r for r in rows if not _is_empty_row(r)]
        out.append((hdr, rows))
    return out


_LABELS = ["Business Name", "Entity Type", "Jurisdiction", "Formation Date in Jurisdiction",
           "Annual Report Due Date", "Business Identification Number", "NV Business ID",
           "Entity Number", "Status", "Mailing Address", "Address", "Name", "Date",
           "Expiration Date", "Termination Date", "Managed By", "Series LLC",
           "SnapShot as of", "Filing Date"]


def _labeled(html: str) -> dict:
    """`Label : value` pairs from the business-details block. Values are bounded by the
    NEXT known label so a missing value can't swallow the rest of the document."""
    txt = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))
    alt = "|".join(re.escape(x) for x in sorted(_LABELS, key=len, reverse=True))
    # A value ends at the next "Some Label :" — ANY capitalised label, not just known
    # ones, otherwise an unlisted label (e.g. "Entity Number:") bleeds into the value,
    # and an empty value swallows the following label text.
    # A value runs until the next KNOWN label, or until inline CSS (".foo {") begins.
    nxt = rf"(?=\s+(?:{alt})\s*:|\s*\.[A-Za-z][\w\-]*\s*\{{|\s*\{{|$)"
    out = {}
    for m in re.finditer(rf"\b({alt})\s*:\s*(.*?){nxt}", txt):
        k, v = m.group(1).strip(), m.group(2).strip()
        v = re.sub(r"[.{].*$", "", v).strip()          # drop trailing inline-CSS noise
        if v and v.lower() not in ("n/a",) and k not in out:
            out[k] = v[:120]
    return out


def _is_empty_row(cells: list) -> bool:
    joined = " ".join(cells).strip().lower()
    return (not joined) or joined.startswith("no records") or "records to view" in joined


def _match(hdr: list, *want: str) -> bool:
    joined = " ".join(hdr).lower()
    return all(w.lower() in joined for w in want)


def parse(html: str) -> dict:
    """Snapshot HTML → {business, registered_agent, officers[], shares[], emails[]}."""
    rec = {"business": {}, "registered_agent": {}, "officers": [], "shares": [], "emails": []}
    if not html:
        return rec

    # NOTE: entity type / status / formation date are deliberately NOT taken from the
    # snapshot — the document renders them label-adjacent with no separator, so a value
    # can absorb the next label's first word. The search grid already carries clean
    # Type / Status / Filing Date, so those win. Only unambiguous fields are read here.
    lab = _labeled(html)
    for src, dst in (("Business Name", "name"), ("Jurisdiction", "jurisdiction"),
                     ("Annual Report Due Date", "annual_report_due"),
                     ("Address", "address"), ("Mailing Address", "mailing_address"),
                     ("Name", "filing_name"), ("Date", "filing_date")):
        if src in lab:
            rec["business"][dst] = lab[src]

    for hdr, rows in _tables(html):
        if not hdr or not rows:
            continue
        # Registered agent: RA Type | Name | Attention | Address... | Email
        if _match(hdr, "ra type", "name"):
            r = rows[0] + [""] * 5
            rec["registered_agent"] = {
                "ra_type": r[0], "name": r[1], "attention": r[2],
                "address": r[3], "email": r[4]}
        # Officers: Date | Title | Name | Attention | Address...
        elif _match(hdr, "title", "name") and _match(hdr, "date"):
            for r in rows:
                r = r + [""] * 5
                if not (r[1] or r[2]):
                    continue
                rec["officers"].append({
                    "date": r[0], "title": r[1], "name": r[2],
                    "attention": r[3], "address": r[4]})
        # Shares: Class/Series | Type | Share Number | Value
        elif _match(hdr, "share"):
            for r in rows:
                r = r + [""] * 4
                rec["shares"].append({
                    "class_series": r[0], "type": r[1], "share_number": r[2], "value": r[3]})

    rec["emails"] = list(dict.fromkeys(EMAIL_RX.findall(html)))
    return rec


CITY_ZIP_RX = re.compile(r",\s*([A-Za-z][A-Za-z .]+),\s*NV,?\s*(\d{5})")


def to_rows(rec: dict, base: dict = None) -> list:
    """Denormalize to ONE ROW PER OFFICER (each officer is a lead), carrying the
    business + registered-agent columns. Falls back to a single RA-only row when the
    filing lists no officers, so an entity is never dropped."""
    base = dict(base or {})
    b, ra = rec.get("business", {}), rec.get("registered_agent", {})
    common = {
        **base,
        "Business_Name": b.get("name", "") or base.get("Name", ""),
        "Entity_Type": base.get("Type", ""),          # from the search grid (clean)
        "Jurisdiction": b.get("jurisdiction", ""),
        "Formation_Date": base.get("Filing Date", ""),
        "Annual_Report_Due": b.get("annual_report_due", ""),
        "Business_Address": b.get("address", ""),
        "Mailing_Address": b.get("mailing_address", ""),
        "RA_Type": ra.get("ra_type", ""),
        "RA_Name": ra.get("name", ""),
        "RA_Address": ra.get("address", ""),
        "RA_Email": ra.get("email", ""),
        "Any_Email": (ra.get("email") or (rec.get("emails") or [""])[0]),
        "Shares": "; ".join(f"{s['class_series']} {s['type']} {s['share_number']} {s['value']}".strip()
                            for s in rec.get("shares", []))[:200],
        "Officer_Count": len(rec.get("officers", [])),
    }
    rows = []
    for o in rec.get("officers", []):
        addr = o.get("address", "")
        cz = CITY_ZIP_RX.search(addr) or CITY_ZIP_RX.search(ra.get("address", ""))
        rows.append({**common,
                     "Officer_Date": o.get("date", ""), "Officer_Title": o.get("title", ""),
                     "Officer_Name": o.get("name", ""), "Officer_Address": addr,
                     "City": cz.group(1).strip() if cz else "",
                     "Zip": cz.group(2) if cz else ""})
    if not rows:
        cz = CITY_ZIP_RX.search(ra.get("address", ""))
        rows.append({**common, "Officer_Date": "", "Officer_Title": "", "Officer_Name": "",
                     "Officer_Address": "",
                     "City": cz.group(1).strip() if cz else "",
                     "Zip": cz.group(2) if cz else ""})
    return rows


COLUMNS = ["Name", "Status", "Filing Date", "Type", "NV Business ID", "Entity Number",
           "businessId", "Business_Name", "Entity_Type", "Jurisdiction", "Formation_Date",
           "Annual_Report_Due", "Business_Address", "Mailing_Address",
           "Officer_Date", "Officer_Title", "Officer_Name", "Officer_Address",
           "RA_Type", "RA_Name", "RA_Address", "RA_Email", "Any_Email",
           "Shares", "Officer_Count", "City", "Zip", "prefix"]
