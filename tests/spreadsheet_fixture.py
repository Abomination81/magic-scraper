"""Small deterministic OOXML packages with independently specified cell values."""

import io
import zipfile

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def package(count=10, *, shared=True, sparse=False):
    strings = "".join(
        f'<si><r><t>{i:08d}</t></r><r><rPr><b/></rPr><t> café</t></r><rPh sb="0" eb="1"><t>PHONETIC</t></rPh></si>'
        for i in range(count)
    )
    data = []
    for i in range(count):
        row = 1000000 if sparse and i == count - 1 else i + 1
        value = f"<v>{i}</v>" if shared else f"<is><t>{i:08d} café</t></is>"
        data.append(
            f'<row r="{row}" hidden="1"><c r="A{row}" t="s">{value}</c><c r="B{row}" s="1"><v>{i}.00</v></c></row>'.replace(
                't="s"', 't="inlineStr"'
            )
            if not shared
            else f'<row r="{row}" hidden="1"><c r="A{row}" t="s">{value}</c><c r="B{row}" s="1"><v>{i}.00</v></c></row>'
        )
    sheet = f'<worksheet xmlns="{NS}" xmlns:r="{REL}"><dimension ref="A1:A1"/><cols><col min="2" max="2" hidden="1"/></cols><sheetData>{"".join(data)}</sheetData><mergeCells><mergeCell ref="D1:E1"/></mergeCells><hyperlinks><hyperlink ref="A1" r:id="link"/></hyperlinks><drawing r:id="drawing"/></worksheet>'
    hidden = f'<worksheet xmlns="{NS}"><sheetData><row r="1"><c r="A1"><f>SUM(1,2)</f><v/></c><c r="B1"><f t="shared" si="0" ref="B1:B2">A1+1</f><v>4</v></c><c r="C1" t="inlineStr"><is><t></t></is></c></row><row r="2"><c r="B2"><f t="shared" si="0"/><v>5</v></c><c r="D2" t="e"><v>#N/A</v></c><c r="E2" t="b"><v>1</v></c><c r="F2" s="1"/></row></sheetData></worksheet>'
    parts = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/book.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{PKG}"><Relationship Id="office" Type="{REL}/officeDocument" Target="xl/book.xml"/></Relationships>',
        "xl/book.xml": f'<workbook xmlns="{NS}" xmlns:r="{REL}"><workbookPr date1904="1"/><definedNames><definedName name="MyRange">Records!$A$1:$B$2</definedName></definedNames><sheets><sheet name="Records" sheetId="1" r:id="data"/><sheet name="Hidden" sheetId="2" state="veryHidden" r:id="hidden"/></sheets></workbook>',
        "xl/_rels/book.xml.rels": f'<Relationships xmlns="{PKG}"><Relationship Id="data" Type="{REL}/worksheet" Target="worksheets/custom.xml"/><Relationship Id="hidden" Type="{REL}/worksheet" Target="worksheets/hidden.xml"/><Relationship Id="strings" Type="{REL}/sharedStrings" Target="strings.xml"/><Relationship Id="styles" Type="{REL}/styles" Target="styles.xml"/></Relationships>',
        "xl/strings.xml": f'<sst xmlns="{NS}" count="{count}" uniqueCount="{count}">{strings}</sst>',
        "xl/styles.xml": f'<styleSheet xmlns="{NS}"><numFmts count="1"><numFmt numFmtId="164" formatCode="00000"/></numFmts><fonts count="1"><font><name val="Calibri"/></font></fonts><fills count="1"><fill><patternFill patternType="none"/></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/><xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs></styleSheet>',
        "xl/worksheets/custom.xml": sheet,
        "xl/worksheets/hidden.xml": hidden,
        "xl/worksheets/_rels/custom.xml.rels": f'<Relationships xmlns="{PKG}"><Relationship Id="link" Type="{REL}/hyperlink" Target="https://example.com/data" TargetMode="External"/><Relationship Id="drawing" Type="{REL}/drawing" Target="../drawings/image.bin"/></Relationships>',
        "xl/drawings/image.bin": b"original binary drawing bytes",
    }
    return pack(parts)


def pack(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, raw in parts.items():
            z.writestr(name, raw.encode() if isinstance(raw, str) else raw)
    return out.getvalue()


def rewrite(raw, name, change):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        parts = {p.filename: z.read(p) for p in z.infolist()}
    parts[name] = change(parts[name])
    return pack(parts)
