"""Labeled mixed PDF fixture: rendered scans are created through independent Poppler."""

import subprocess
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
import pymupdf


def ruled(c, x, y, values, widths, height=30):
    for i, row in enumerate(values):
        left = x
        for text, width in zip(row, widths):
            c.rect(left, y - (i + 1) * height, width, height)
            c.setFont("Helvetica", 13)
            c.drawString(left + 7, y - i * height - 20, text)
            left += width


def mixed_pdf(ROOT):
    ROOT.mkdir(parents=True, exist_ok=True)
    scan = ROOT / "scan-source.pdf"
    c = canvas.Canvas(str(scan), pagesize=(500, 300))
    c.setFont("Helvetica-Bold", 25)
    c.drawString(30, 255, "SCANNED INVENTORY")
    ruled(c, 30, 210, [["Item", "Count"], ["Delta", "42"], ["Epsilon", "73"]], [260, 150], 45)
    c.save()
    subprocess.run(
        ["pdftoppm", "-singlefile", "-scale-to", "1800", "-png", str(scan), str(ROOT / "scan")],
        check=True,
        capture_output=True,
    )
    mix = ROOT / "mixed-source.pdf"
    c = canvas.Canvas(str(mix), pagesize=(500, 120))
    c.setFont("Helvetica-Bold", 24)
    c.drawString(30, 70, "Hidden scan total 8642")
    c.save()
    subprocess.run(
        ["pdftoppm", "-singlefile", "-scale-to", "1800", "-png", str(mix), str(ROOT / "mixed")],
        check=True,
        capture_output=True,
    )
    path = ROOT / "mixed-document.pdf"
    c = canvas.Canvas(str(path), pagesize=(612, 792))
    c.setTitle("V3 mixed PDF verification")
    c.setFont("Helvetica-Bold", 22)
    c.drawString(45, 745, "ACQUISITION TEST")
    c.setFont("Helvetica", 12)
    c.drawString(45, 715, "Native text, duplicate table headers, forms, links and attachments.")
    ruled(
        c, 45, 670, [["Name", "Value", "Value"], ["Alpha", "10", "20"], ["Beta", "30", "40"]], [190, 130, 130]
    )
    c.linkURL("https://example.test/moved-data?format=json", (45, 500, 400, 525), relative=0)
    c.drawString(45, 510, "Published data endpoint")
    c.showPage()
    c.drawImage(ImageReader(str(ROOT / "scan.png")), 40, 200, width=530, height=318)
    c.showPage()
    c.setFont("Helvetica", 13)
    c.drawString(45, 735, "This page has enough native text to hide a missed scan in the old routing logic.")
    c.drawImage(ImageReader(str(ROOT / "mixed.png")), 45, 400, width=500, height=120)
    c.showPage()
    c.save()
    doc = pymupdf.open(path)
    for number, value in [(0, "A100"), (2, "B200")]:
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name = "account"
        widget.field_value = value
        widget.rect = pymupdf.Rect(45, 300 if number == 0 else 500, 230, 330 if number == 0 else 530)
        doc[number].add_widget(widget)
    doc[0].add_text_annot((550, 60), "Reviewer note: verify every row.")
    doc[0].add_file_annot((550, 100), b"item,count\nAlpha,10\n", "note.csv")
    doc.embfile_add("details.json", b'{"company":"Alpha","count":10}\n', filename="../../details.json")
    doc.set_toc([[1, "Digital facts", 1], [1, "Scanned inventory", 2], [1, "Mixed content", 3]])
    doc[2].set_rotation(90)
    doc.save(ROOT / "fixture.pdf")
    doc.close()
    return ROOT / "fixture.pdf"
