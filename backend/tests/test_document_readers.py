"""Structured document extraction, paging, resource bounds and confinement."""

import asyncio
import json

import pytest
from document_helpers import (
    A,
    P,
    R,
    S,
    package,
    pdf_bytes,
    pptx_bytes,
    pptx_parts,
    xlsx_bytes,
    xlsx_parts,
)
from test_file_tools import context, execute, failure, success

from app import document_support as support
from app import file_tools, office_readers, pdf_reader
from app.attachment_context import with_attachment_context
from app.tool_context import ToolContext

FACTORIES = {"pdf": lambda text: pdf_bytes((text,)), "xlsx": xlsx_bytes, "pptx": pptx_bytes}


async def test_pdf_pages_partial_scans_and_source_size(tmp_path):
    raw = pdf_bytes(("First page", None, "Third page"), compressed=True)
    (tmp_path / "report.pdf").write_bytes(raw)
    payload, _ = await execute(tmp_path, "read_file", {"path": "report.pdf"})
    value = success(payload)
    assert value["format"] == "pdf" and value["page_count"] == 3
    assert value["pages_without_text"] == [2]
    assert value["source_size_bytes"] == len(raw)
    assert value["offset_basis"] == "extracted_utf8"
    assert value["content"].index("First page") < value["content"].index("[PDF page 2/3]")
    assert value["content"].index("[PDF page 2/3]") < value["content"].index("Third page")
    assert "may need OCR" in value["content"] and value["limitations"]


async def test_pdf_unicode_text_and_character_boundary(tmp_path):
    (tmp_path / "中文.pdf").write_bytes(pdf_bytes(("会议结论😀：测试成功。",)))
    payload, _ = await execute(tmp_path, "read_file", {"path": "中文.pdf"})
    content = success(payload)["content"]
    assert "会议结论😀：测试成功。" in content
    bad = content.encode().index("会".encode()) + 1
    payload, result = await execute(tmp_path, "read_file", {"path": "中文.pdf", "byte_offset": bad})
    failure(payload, result, "invalid_offset", tmp_path)


async def test_search_text_does_not_search_pdf_container_bytes(tmp_path):
    (tmp_path / "file.pdf").write_bytes(pdf_bytes(("needle",)))
    payload, result = await execute(
        tmp_path, "search_text", {"path": "file.pdf", "query": "needle"}
    )
    failure(payload, result, "binary_file", tmp_path)
    payload, _ = await execute(tmp_path, "search_text", {"query": "needle"})
    assert not success(payload)["matches"] and payload["data"]["skipped"]["binary"] == 1


@pytest.mark.parametrize(
    "raw,code",
    [
        (pdf_bytes((None,)), "document_needs_ocr"),
        (pdf_bytes(password="password"), "encrypted_document"),
        (b"not a PDF", "invalid_document"),
    ],
)
async def test_pdf_unreadable_is_explicit_error(tmp_path, raw, code):
    (tmp_path / "report.pdf").write_bytes(raw)
    payload, result = await execute(tmp_path, "read_file", {"path": "report.pdf"})
    failure(payload, result, code, tmp_path)


async def test_xlsx_order_coordinates_shared_strings_formulas_and_raw_values(tmp_path):
    (tmp_path / "book.xlsx").write_bytes(xlsx_bytes())
    payload, _ = await execute(tmp_path, "read_file", {"path": "book.xlsx"})
    value = success(payload)
    rows = [json.loads(line) for line in value["content"].splitlines()]
    assert [r["worksheet"] for r in rows if "worksheet" in r] == ["销售数据", "隐藏页"]
    assert value["sheet_count"] == 2 and value["cell_count"] == 9
    assert value["formula_count"] == 3 and value["formulas_without_cached_values"] == 1
    assert value["date_system"] == "1904"
    cells = {r["cell"]: r for r in rows if "cell" in r and r["cell"] != "A1"}
    assert rows[1]["value"] == "SHEET-BODY-42 中文"
    assert cells["B1"]["value"] == "123.4500" and cells["C1"]["value"] is True
    assert cells["D1"]["number_format"] == "yyyy-mm-dd" and cells["D1"]["value"] == "45000"
    assert cells["A3"]["formula"]["text"] == "SUM(B1,1)"
    assert cells["A3"]["cached_value"] == "124.45" and cells["A3"]["row_hidden"]
    assert cells["B3"]["cached_value"] is None and not cells["B3"]["cached_value_available"]
    assert cells["B4"]["formula"]["si"] == "0" and cells["B4"]["formula"]["text"] is None
    assert cells["D3"]["value"] == "#DIV/0!"
    assert {"merged_range": "A5:C5"} in rows
    assert "not-cell-text" not in value["content"]


async def test_pptx_presentation_order_tables_and_speaker_notes(tmp_path):
    (tmp_path / "slides.pptx").write_bytes(pptx_bytes())
    payload, _ = await execute(tmp_path, "read_file", {"path": "slides.pptx"})
    value = success(payload)
    assert value["slide_count"] == 2 and value["notes_count"] == 1
    text = value["content"]
    assert text.index("SLIDE-BODY-42") < text.index("演讲备注") < text.index("最后一页")
    assert "负责人\t期限" in text and "[Slide 2/2; hidden=True]" in text
    assert "999" not in text


@pytest.mark.parametrize("format", ["xlsx", "pptx"])
async def test_strict_office_namespaces_are_supported(tmp_path, format):
    parts = xlsx_parts() if format == "xlsx" else pptx_parts()
    for key, value in parts.items():
        parts[key] = (
            value.replace(S, "http://purl.oclc.org/ooxml/spreadsheetml/main")
            .replace(P, "http://purl.oclc.org/ooxml/presentationml/main")
            .replace(A, "http://purl.oclc.org/ooxml/drawingml/main")
            .replace(R, "http://purl.oclc.org/ooxml/officeDocument/relationships")
        )
    (tmp_path / f"strict.{format}").write_bytes(package(parts))
    payload, _ = await execute(tmp_path, "read_file", {"path": f"strict.{format}"})
    assert "BODY-42" in success(payload)["content"]


@pytest.mark.parametrize("format", FACTORIES)
async def test_document_pages_reassemble_losslessly_and_keep_original_unchanged(tmp_path, format):
    raw = FACTORIES[format]("Paged content " * 80)
    path = tmp_path / f"file.{format.upper()}"
    path.write_bytes(raw)
    full, _ = await execute(tmp_path, "read_file", {"path": path.name, "max_bytes": 32768})
    expected = success(full)["content"]
    offset, collected = 0, []
    while True:
        payload, _ = await execute(
            tmp_path, "read_file", {"path": path.name, "byte_offset": offset, "max_bytes": 127}
        )
        data = success(payload)
        collected.append(data["content"])
        assert data["bytes_read"] == len(data["content"].encode())
        if data["eof"]:
            assert data["next_offset"] is None
            break
        assert payload["truncated"] and data["next_offset"] > offset
        offset = data["next_offset"]
    assert "".join(collected) == expected and path.read_bytes() == raw
    payload, result = await execute(
        tmp_path, "read_file", {"path": path.name, "byte_offset": len(expected.encode()) + 1}
    )
    failure(payload, result, "invalid_offset", tmp_path)


@pytest.mark.parametrize("format", ["xlsx", "pptx"])
async def test_document_unicode_offsets_and_large_escaped_output(tmp_path, format):
    (tmp_path / f"big.{format}").write_bytes(FACTORIES[format]('"' * 40_000 + "中文"))
    full, _ = await execute(tmp_path, "read_file", {"path": f"big.{format}", "max_bytes": 32768})
    assert "output_limit" in success(full)["truncation_reasons"]
    (tmp_path / f"unicode.{format}").write_bytes(FACTORIES[format]("中文"))
    full, _ = await execute(tmp_path, "read_file", {"path": f"unicode.{format}"})
    content = success(full)["content"].encode()
    bad = content.index("中".encode()) + 1
    payload, result = await execute(
        tmp_path, "read_file", {"path": f"unicode.{format}", "byte_offset": bad}
    )
    failure(payload, result, "invalid_offset", tmp_path)


@pytest.mark.parametrize("format", FACTORIES)
async def test_new_formats_reject_symlinks_and_missing_documents(tmp_path, format):
    actual = tmp_path / f"file.{format}"
    actual.write_bytes(FACTORIES[format]("secret"))
    alias = tmp_path / f"link.{format}"
    alias.symlink_to(actual)
    payload, result = await execute(tmp_path, "read_file", {"path": alias.name})
    failure(payload, result, "path_not_allowed", tmp_path)
    payload, result = await execute(tmp_path, "read_file", {"path": f"absent.{format}"})
    failure(payload, result, "file_not_found", tmp_path)


@pytest.mark.parametrize("format", ["xlsx", "pptx"])
@pytest.mark.parametrize("bad", ["external", "traversal", "missing", "corrupt", "dtd"])
async def test_unsafe_or_broken_packages_never_follow_external_parts(tmp_path, format, bad):
    parts = xlsx_parts() if format == "xlsx" else pptx_parts()
    base = "xl/workbook.xml" if format == "xlsx" else "ppt/presentation.xml"
    relations = (
        "xl/_rels/workbook.xml.rels" if format == "xlsx" else "ppt/_rels/presentation.xml.rels"
    )
    target = "worksheets/sheet2.xml" if format == "xlsx" else "slides/slide2.xml"
    code = "invalid_document"
    if bad == "external":
        parts[relations] = parts[relations].replace(
            f'Target="{target}"', 'TargetMode="External" Target="https://example.com/secret.xml"'
        )
        code = "unsafe_document"
    elif bad == "traversal":
        parts[relations] = parts[relations].replace(target, "../../outside.xml")
        code = "unsafe_document"
    elif bad == "missing":
        del parts[("xl/" if format == "xlsx" else "ppt/") + target]
    elif bad == "corrupt":
        parts[base] = "<unclosed"
    else:
        parts[base] = '<!DOCTYPE unsafe [<!ENTITY e SYSTEM "file:///etc/passwd">]>' + parts[base]
        code = "unsafe_document"
    (tmp_path / f"bad.{format}").write_bytes(package(parts))
    payload, result = await execute(tmp_path, "read_file", {"path": f"bad.{format}"})
    failure(payload, result, code, tmp_path)


@pytest.mark.parametrize(
    "limit",
    [
        "MAX_ENTRIES",
        "MAX_PART_BYTES",
        "MAX_XML_BYTES",
        "MAX_PARTS",
        "MAX_TEXT_BYTES",
        "MAX_SOURCE_BYTES",
    ],
)
async def test_office_package_budgets_are_enforced(tmp_path, monkeypatch, limit):
    (tmp_path / "file.xlsx").write_bytes(xlsx_bytes())
    monkeypatch.setattr(support, limit, 1)
    payload, result = await execute(tmp_path, "read_file", {"path": "file.xlsx"})
    failure(payload, result, "document_limit_exceeded", tmp_path)


@pytest.mark.parametrize(
    "format,attribute", [("xlsx", "MAX_SHEETS"), ("xlsx", "MAX_CELLS"), ("pptx", "MAX_SLIDES")]
)
async def test_office_structure_budgets(tmp_path, monkeypatch, format, attribute):
    (tmp_path / f"file.{format}").write_bytes(FACTORIES[format]("text"))
    monkeypatch.setattr(office_readers, attribute, 1)
    payload, result = await execute(tmp_path, "read_file", {"path": f"file.{format}"})
    failure(payload, result, "document_limit_exceeded", tmp_path)


@pytest.mark.parametrize(
    "attribute", ["MAX_PAGES", "MAX_STREAM_BYTES", "MAX_TOTAL_STREAM_BYTES", "MAX_SOURCE_BYTES"]
)
async def test_pdf_page_stream_and_source_budgets(tmp_path, monkeypatch, attribute):
    (tmp_path / "file.pdf").write_bytes(pdf_bytes(("hello" * 100, "world"), compressed=True))
    monkeypatch.setattr(pdf_reader, attribute, 1)
    payload, result = await execute(tmp_path, "read_file", {"path": "file.pdf"})
    failure(payload, result, "document_limit_exceeded", tmp_path)


@pytest.mark.parametrize("format", FACTORIES)
def test_cancel_during_parse_propagates_instead_of_returning_partial_success(
    tmp_path, monkeypatch, format
):
    path = tmp_path / f"file.{format}"
    path.write_bytes(FACTORIES[format]("text " * 100))
    calls = 0

    def cancel(self):
        nonlocal calls
        calls += 1
        if calls == 12:
            raise asyncio.CancelledError

    monkeypatch.setattr(ToolContext, "check_cancelled", cancel)
    with pytest.raises(asyncio.CancelledError):
        file_tools._read_file(file_tools.ReadFileInput(path=path.name), context(tmp_path))


@pytest.mark.parametrize("format", FACTORIES)
def test_old_binary_attachments_receive_current_reading_capabilities(format):
    message = {"role": "user", "content": [{"type": "text", "text": "read"}]}
    file = {
        "name": f"report.{format}",
        "path": f"uploads/old/report.{format}",
        "size_bytes": 12,
        "content_type": "application/octet-stream",
        "readable_text": False,
    }
    value = with_attachment_context(message, [file])
    assert f'"read_format":"{format}"' in value["content"][-1]["text"]
    assert "即使 readable_text=false 也应读取" in value["content"][-1]["text"]
    assert file["readable_text"] is False and len(message["content"]) == 1
