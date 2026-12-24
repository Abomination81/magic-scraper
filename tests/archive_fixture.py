"""Mixed real formats and a nested ZIP for acquisition behavior checks."""

import io
import zipfile


def mixed_archive(count=25, link=None):
    import pyarrow as pa
    import pyarrow.parquet as pq
    import pymupdf
    from spreadsheet_fixture import package, rewrite

    csv = ("id,value\n" + "".join(f"{i:08d},row {i}\n" for i in range(count))).encode()
    parquet = io.BytesIO()
    pq.write_table(
        pa.table({"id": list(range(count)), "value": [f"row {i}" for i in range(count)]}),
        parquet,
        row_group_size=113,
    )
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Archive document preserves original evidence.")
    if link:
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(72, 60, 330, 78), "uri": link})
    pdf = doc.tobytes()
    doc.close()
    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("nested.csv", b"id,value\n1,nested one\n2,nested two\n")
    output = io.BytesIO()
    workbook = package(count)
    if link:
        workbook = rewrite(
            workbook, "xl/strings.xml", lambda raw: raw.replace(b"00000000 caf\xc3\xa9", link.encode())
        )
    entries = [
        ("data/records.csv", csv),
        ("alias/records.csv", csv),
        ("sheets/report.xlsx", workbook),
        ("data/records.parquet", parquet.getvalue()),
        ("documents/report.pdf", pdf),
        ("bundles/nested.zip", nested.getvalue()),
        ("notes/readme.txt", b"Original notes are retained."),
    ]
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
    return output.getvalue()
