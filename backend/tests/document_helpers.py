"""Small in-memory documents with deterministic content and package ordering."""

import io
import zipfile
from xml.sax.saxutils import escape

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def package(parts):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in parts.items():
            archive.writestr(name, value)
    return output.getvalue()


def rels(*items):
    return (
        f'<Relationships xmlns="{PKG}">'
        + "".join(
            f'<Relationship Id="{rid}" Type="{R}/{kind}" Target="{target}"/>'
            for rid, kind, target in items
        )
        + "</Relationships>"
    )


def xlsx_parts(text="SHEET-BODY-42"):
    return {
        "xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}"><workbookPr date1904="1"/>'
        '<sheets><sheet name="销售数据" sheetId="2" r:id="second"/>'
        '<sheet name="隐藏页" sheetId="1" state="hidden" r:id="first"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": rels(
            ("first", "worksheet", "worksheets/sheet1.xml"),
            ("second", "worksheet", "worksheets/sheet2.xml"),
            ("strings", "sharedStrings", "sharedStrings.xml"),
            ("styles", "styles", "styles.xml"),
        ),
        "xl/sharedStrings.xml": f'<sst xmlns="{S}"><si><r><t>{escape(text)}</t></r>'
        "<r><t> 中文</t></r><rPh><t>not-cell-text</t></rPh></si></sst>",
        "xl/styles.xml": f'<styleSheet xmlns="{S}"><numFmts count="1">'
        '<numFmt numFmtId="165" formatCode="yyyy-mm-dd"/></numFmts>'
        '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="165"/></cellXfs></styleSheet>',
        "xl/worksheets/sheet2.xml": f'<worksheet xmlns="{S}"><dimension ref="A1:XFD1048576"/>'
        '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c>'
        '<c r="B1"><v>123.4500</v></c><c r="C1" t="b"><v>1</v></c>'
        '<c r="D1" s="1"><v>45000</v></c></row>'
        '<row r="3" hidden="1"><c r="A3"><f>SUM(B1,1)</f><v>124.45</v></c>'
        '<c r="B3"><f t="shared" si="0" ref="B3:B4">A3+1</f><v/></c>'
        '<c r="D3" t="e"><v>#DIV/0!</v></c></row><row r="4">'
        '<c r="B4"><f t="shared" si="0"/><v>9</v></c></row></sheetData>'
        '<mergeCells><mergeCell ref="A5:C5"/></mergeCells></worksheet>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{S}"><sheetData><row r="1">'
        '<c r="A1" t="inlineStr"><is><t>隐藏文字</t></is></c>'
        "</row></sheetData></worksheet>",
    }


def xlsx_bytes(text="SHEET-BODY-42"):
    return package(xlsx_parts(text))


def paragraph(text):
    return f"<a:p><a:r><a:t>{escape(text)}</a:t></a:r></a:p>"


def pptx_parts(text="SLIDE-BODY-42"):
    return {
        "ppt/presentation.xml": f'<p:presentation xmlns:p="{P}" xmlns:r="{R}">'
        '<p:sldIdLst><p:sldId id="300" r:id="second"/><p:sldId id="301" r:id="first"/>'
        "</p:sldIdLst></p:presentation>",
        "ppt/_rels/presentation.xml.rels": rels(
            ("first", "slide", "slides/slide1.xml"), ("second", "slide", "slides/slide2.xml")
        ),
        "ppt/slides/slide2.xml": f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree>'
        f"<p:grpSp><p:sp><p:txBody>{paragraph(text)}{paragraph('第二段')}</p:txBody></p:sp></p:grpSp>"
        "<p:graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr>"
        f"<a:tc><a:txBody>{paragraph('负责人')}</a:txBody></a:tc>"
        f"<a:tc><a:txBody>{paragraph('期限')}</a:txBody></a:tc>"
        "</a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame></p:spTree></p:cSld></p:sld>",
        "ppt/slides/slide1.xml": f'<p:sld xmlns:p="{P}" xmlns:a="{A}" show="0"><p:cSld>'
        f"<p:spTree><p:sp><p:txBody>{paragraph('最后一页')}</p:txBody></p:sp>"
        "</p:spTree></p:cSld></p:sld>",
        "ppt/slides/_rels/slide2.xml.rels": rels(
            ("notes", "notesSlide", "../notesSlides/notesSlide7.xml")
        ),
        "ppt/notesSlides/notesSlide7.xml": f'<p:notes xmlns:p="{P}" xmlns:a="{A}"><p:cSld>'
        '<p:spTree><p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
        f"<p:txBody>{paragraph('演讲备注')}</p:txBody></p:sp><p:sp><p:nvSpPr>"
        '<p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>'
        f"<p:txBody>{paragraph('999')}</p:txBody></p:sp></p:spTree></p:cSld></p:notes>",
    }


def pptx_bytes(text="SLIDE-BODY-42"):
    return package(pptx_parts(text))


def pdf_bytes(pages=("PDF-BODY-42",), *, password=None, compressed=False):
    writer = PdfWriter()
    unicode_chars = sorted(set("".join(text or "" for text in pages)))
    unicode_map = (
        {char: n for n, char in enumerate(unicode_chars, 1)}
        if any(ord(c) > 127 for c in unicode_chars)
        else {}
    )
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    if unicode_map:
        cmap = DecodedStreamObject()
        mapping = "\n".join(
            f"<{code:04x}> <{char.encode('utf-16-be').hex()}>" for char, code in unicode_map.items()
        )
        cmap.set_data(
            (
                "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
                "/CMapName /FixtureUnicode def /CMapType 2 def\n"
                "1 begincodespacerange <0000> <ffff> endcodespacerange\n"
                f"{len(unicode_map)} beginbfchar\n{mapping}\nendbfchar\n"
                "endcmap CMapName currentdict /CMap defineresource pop end end"
            ).encode()
        )
        descendant = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/CIDFontType2"),
                NameObject("/BaseFont"): NameObject("/Fixture"),
                NameObject("/CIDSystemInfo"): DictionaryObject(
                    {
                        NameObject("/Registry"): TextStringObject("Adobe"),
                        NameObject("/Ordering"): TextStringObject("Identity"),
                        NameObject("/Supplement"): NumberObject(0),
                    }
                ),
            }
        )
        font = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type0"),
                    NameObject("/BaseFont"): NameObject("/Fixture"),
                    NameObject("/Encoding"): NameObject("/Identity-H"),
                    NameObject("/DescendantFonts"): ArrayObject([writer._add_object(descendant)]),
                    NameObject("/ToUnicode"): writer._add_object(cmap),
                }
            )
        )
    for text in pages:
        page = writer.add_blank_page(width=300, height=300)
        if text is not None:
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
            )
            contents = DecodedStreamObject()
            literal = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            operand = (
                "<" + "".join(f"{unicode_map[c]:04x}" for c in text) + ">"
                if unicode_map
                else f"({literal})"
            )
            contents.set_data(f"BT /F1 12 Tf 20 200 Td {operand} Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(
                contents.flate_encode() if compressed else contents
            )
    if password:
        writer.encrypt(password)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()
