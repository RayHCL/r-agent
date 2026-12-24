"""Read XLSX/PPTX XML parts in package order without executing formulas or links."""

import re
import zipfile
import zlib
from xml.parsers import expat

from app.document_support import (
    Package,
    TextOutput,
    document_limit,
    invalid_document,
    relationship_target,
)
from app.tools import ToolFailure

SHEET_NS = {
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "http://purl.oclc.org/ooxml/spreadsheetml/main",
}
SLIDE_NS = {
    "http://schemas.openxmlformats.org/presentationml/2006/main",
    "http://purl.oclc.org/ooxml/presentationml/main",
}
DRAW_NS = {
    "http://schemas.openxmlformats.org/drawingml/2006/main",
    "http://purl.oclc.org/ooxml/drawingml/main",
}
REL_NS = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
}
MAX_SHEETS = 50
MAX_SLIDES = 200
MAX_CELLS = 100_000
CELL_REF = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
XLSX_LIMITATIONS = [
    "Stored cell values and number format metadata, not rendered formatting; date serials are raw.",
    "Formulas are never executed or recalculated. Cached values may be stale or absent.",
    "Shared/array formulas retain their metadata; shared formulas are not expanded per cell.",
    "Only stored cells are listed. Hidden sheets/rows are included and labeled; merges are listed.",
    "Images, charts, comments, macros, external data and links are not evaluated or loaded.",
]
PPTX_LIMITATIONS = [
    "Slide text, tables and speaker notes only, in presentation order; hidden slides are labeled.",
    "Shape order follows XML order, not guaranteed visual reading order. No layout reconstruction.",
    "Images, charts, SmartArt, animations, embedded objects and master text are not extracted.",
]


def kind(node, namespaces):
    namespace, _, name = node.tag.rpartition("}")
    return name if namespace in namespaces else None


def child(node, name, namespaces):
    return next((c for c in node if kind(c, namespaces) == name), None)


def rid(node):
    return next((node.get(f"{ns}}}id") for ns in REL_NS if node.get(f"{ns}}}id")), None)


def rich_text(node):
    # Phonetic guides (rPh) are annotations, not duplicate cell text.
    return "".join(
        (item.text or "")
        if kind(item, SHEET_NS) == "t"
        else "".join(c.text or "" for c in item if kind(c, SHEET_NS) == "t")
        for item in node
        if kind(item, SHEET_NS) in {"t", "r"}
    )


def index(value, limit):
    if not re.fullmatch(r"[0-9]{1,7}", value or "") or int(value) >= limit:
        raise invalid_document()
    return int(value)


def column_name(number):
    value = ""
    while number:
        number, last = divmod(number - 1, 26)
        value = chr(65 + last) + value
    return value


def coordinates(value):
    match = CELL_REF.fullmatch(value)
    if match is None:
        raise invalid_document()
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - 64
    if column > 16384 or int(match[2]) > 1048576:
        raise invalid_document()
    return column, int(match[2])


def xlsx(package, output):
    source = "xl/workbook.xml"
    workbook = package.xml(source)
    if kind(workbook, SHEET_NS) != "workbook":
        raise invalid_document()
    relations = package.relationships(source)
    sheets = child(workbook, "sheets", SHEET_NS)
    if sheets is None:
        raise invalid_document()
    selected = [s for s in sheets if kind(s, SHEET_NS) == "sheet"]
    if len(selected) > MAX_SHEETS:
        raise document_limit()
    shared, styles, formats = [], [], {}
    for relation in relations.values():
        relation_kind = relation.get("Type", "").rsplit("/", 1)[-1]
        if relation_kind not in {"sharedStrings", "styles"}:
            continue
        part = package.xml(relationship_target(source, relation, relation_kind, "xl"))
        if relation_kind == "sharedStrings":
            if kind(part, SHEET_NS) != "sst":
                raise invalid_document()
            shared = [rich_text(si) for si in part if kind(si, SHEET_NS) == "si"]
        else:
            if kind(part, SHEET_NS) != "styleSheet":
                raise invalid_document()
            for group in part:
                if kind(group, SHEET_NS) == "numFmts":
                    formats.update({n.get("numFmtId"): n.get("formatCode", "") for n in group})
                elif kind(group, SHEET_NS) == "cellXfs":
                    styles = [n.get("numFmtId", "0") for n in group]
    properties = child(workbook, "workbookPr", SHEET_NS)
    date_system = (
        "1904" if properties is not None and properties.get("date1904") in {"1", "true"} else "1900"
    )
    cells = formulas = missing_caches = 0
    for sheet_number, sheet in enumerate(selected, 1):
        package.context.check_cancelled()
        name = sheet.get("name", "")
        if not name or len(name) > 128:
            raise invalid_document()
        path = relationship_target(source, relations.get(rid(sheet)), "worksheet", "xl")
        root = package.xml(path)
        if kind(root, SHEET_NS) != "worksheet":
            raise invalid_document()
        output.json(
            {"worksheet": name, "index": sheet_number, "state": sheet.get("state", "visible")}
        )
        rows = child(root, "sheetData", SHEET_NS)
        previous_row = 0
        for row in rows if rows is not None else []:
            if kind(row, SHEET_NS) != "row":
                continue
            row_number = index(row.get("r", str(previous_row + 1)), 1048577)
            if row_number < 1 or row_number <= previous_row:
                raise invalid_document()
            previous_row, previous_column = row_number, 0
            for cell in row:
                if kind(cell, SHEET_NS) != "c":
                    continue
                package.context.check_cancelled()
                cells += 1
                if cells > MAX_CELLS:
                    raise document_limit()
                ref = cell.get("r", f"{column_name(previous_column + 1)}{row_number}")
                column, actual_row = coordinates(ref)
                if actual_row != row_number or column <= previous_column:
                    raise invalid_document()
                previous_column = column
                value = child(cell, "v", SHEET_NS)
                formula = child(cell, "f", SHEET_NS)
                data_type = cell.get("t", "n")
                if data_type not in {"n", "s", "inlineStr", "str", "b", "e", "d"}:
                    raise invalid_document()
                raw = value.text if value is not None else None
                if data_type == "s" and raw is not None:
                    raw = shared[index(raw, len(shared))]
                elif data_type == "inlineStr":
                    inline = child(cell, "is", SHEET_NS)
                    raw = rich_text(inline) if inline is not None else ""
                elif data_type == "b" and raw is not None:
                    if raw not in {"0", "1"}:
                        raise invalid_document()
                    raw = raw == "1"
                record = {"cell": ref, "type": data_type, "value": raw}
                if row.get("hidden") in {"1", "true"}:
                    record["row_hidden"] = True
                if cell.get("s") is not None:
                    style = styles[index(cell.get("s"), len(styles))]
                    record["number_format_id"] = style
                    if style in formats:
                        record["number_format"] = formats[style]
                if formula is not None:
                    formulas += 1
                    available = value is not None and (value.text is not None or data_type == "str")
                    if not available:
                        missing_caches += 1
                    record.pop("value")
                    record.update(
                        formula={"text": formula.text, **formula.attrib},
                        cached_value=raw if available else None,
                        cached_value_available=available,
                    )
                output.json(record)
        merges = child(root, "mergeCells", SHEET_NS)
        if merges is not None:
            for merge in merges:
                output.json({"merged_range": merge.get("ref", "")})
    return {
        "sheet_count": len(selected),
        "cell_count": cells,
        "formula_count": formulas,
        "formulas_without_cached_values": missing_caches,
        "date_system": date_system,
        "limitations": XLSX_LIMITATIONS,
    }


def drawing_text(node, context):
    context.check_cancelled()
    tag = kind(node, DRAW_NS)
    if tag == "t":
        return node.text or ""
    if tag == "br":
        return "\n"
    if tag == "tab":
        return "\t"
    return "".join(drawing_text(c, context) for c in node)


def slide_blocks(node, context, *, notes=False):
    context.check_cancelled()
    # For notes, ignore placeholders for slide image, page number, date and footer.
    if notes and kind(node, SLIDE_NS) == "sp":
        ph = next((n for n in node.iter() if kind(n, SLIDE_NS) == "ph"), None)
        if ph is not None and ph.get("type") != "body":
            return
    if kind(node, DRAW_NS) == "p":
        yield drawing_text(node, context)
    elif kind(node, DRAW_NS) == "tr":
        yield "\t".join(
            " / ".join(slide_blocks(cell, context)) for cell in node if kind(cell, DRAW_NS) == "tc"
        )
    elif node.tag == "http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent":
        choice = next(iter(node), None)
        if choice is not None:
            yield from slide_blocks(choice, context, notes=notes)
    else:
        for item in node:
            yield from slide_blocks(item, context, notes=notes)


def pptx(package, output):
    source = "ppt/presentation.xml"
    root = package.xml(source)
    if kind(root, SLIDE_NS) != "presentation":
        raise invalid_document()
    relations = package.relationships(source)
    slides = child(root, "sldIdLst", SLIDE_NS)
    selected = [s for s in slides if kind(s, SLIDE_NS) == "sldId"] if slides is not None else []
    if len(selected) > MAX_SLIDES:
        raise document_limit()
    notes_count = 0
    for number, slide in enumerate(selected, 1):
        path = relationship_target(source, relations.get(rid(slide)), "slide", "ppt")
        document = package.xml(path)
        if kind(document, SLIDE_NS) != "sld":
            raise invalid_document()
        output.add(f"[Slide {number}/{len(selected)}; hidden={document.get('show') == '0'}]")
        for block in slide_blocks(document, package.context):
            output.add(block)
        for relation in package.relationships(path).values():
            if not relation.get("Type", "").endswith("/notesSlide"):
                continue
            notes_path = relationship_target(path, relation, "notesSlide", "ppt")
            notes = package.xml(notes_path)
            if kind(notes, SLIDE_NS) != "notes":
                raise invalid_document()
            notes_count += 1
            output.add(f"[Speaker notes for slide {number}]")
            for block in slide_blocks(notes, package.context, notes=True):
                output.add(block)
    return {
        "slide_count": len(selected),
        "notes_count": notes_count,
        "limitations": PPTX_LIMITATIONS,
    }


def extract_office(descriptor, context, format):
    output = TextOutput(context)
    try:
        with Package(descriptor, context) as package:
            metadata = (xlsx if format == "xlsx" else pptx)(package, output)
            return output.bytes(), {**metadata, "extracted_parts": package.parts}
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        expat.ExpatError,
        EOFError,
        ValueError,
        KeyError,
        IndexError,
        zlib.error,
    ):
        raise invalid_document() from None
    except (NotImplementedError, RuntimeError):
        raise ToolFailure(
            "unsupported_document", "The archive compression or encryption is unsupported."
        ) from None
