"""Word extraction preserves useful structure without unpacking untrusted archives."""

import asyncio
import io
import os
import zipfile

import pytest
from test_file_tools import context, execute, failure, success

from app import docx_reader
from app import file_tools as files
from app.attachment_context import with_attachment_context
from app.tool_context import ToolContext

WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx_bytes(body, *, extra=None, namespace=WORD, raw=None):
    xml = (
        raw
        if raw is not None
        else (f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>').encode()
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)
        for name, content in (extra or {}).items():
            archive.writestr(name, content)
    return output.getvalue()


def paragraph(value):
    return f"<w:p><w:r><w:t>{value}</w:t></w:r></w:p>"


async def test_paragraphs_tables_runs_hyperlinks_and_revisions_in_document_order(tmp_path):
    body = (
        "<w:p><w:r><w:t>会议</w:t></w:r><w:hyperlink><w:r><w:t>纪要</w:t></w:r></w:hyperlink>"
        "<w:r><w:tab/><w:t>一</w:t><w:br/><w:t>二</w:t></w:r>"
        "<w:del><w:r><w:delText>已删除</w:delText><w:t>忽略</w:t></w:r></w:del>"
        "<w:ins><w:r><w:t>新增</w:t></w:r></w:ins>"
        "<w:r><w:instrText>DO NOT EXECUTE</w:instrText></w:r></w:p>"
        "<w:tbl><w:tr><w:tc>"
        + paragraph("负责人")
        + "</w:tc><w:tc>"
        + paragraph("期限")
        + "</w:tc></w:tr><w:tr><w:tc>"
        + paragraph("张三")
        + "</w:tc><w:tc>"
        + paragraph("周五")
        + "</w:tc></w:tr></w:tbl>"
        + paragraph("结束")
    )
    raw = docx_bytes(body)
    (tmp_path / "会议.DOCX").write_bytes(raw)
    payload, _ = await execute(tmp_path, "read_file", {"path": "会议.DOCX"})
    data = success(payload)
    assert data["content"] == "会议纪要\t一\n二新增\n负责人\t期限\n张三\t周五\n结束"
    assert data["source_size_bytes"] == len(raw)
    assert data["size_bytes"] == len(data["content"].encode())
    assert data["format"] == "docx" and data["offset_basis"] == "extracted_utf8"
    assert data["limitations"] and data["eof"] and not payload["truncated"]


async def test_headers_footnotes_strict_namespaces_and_alternate_content(tmp_path):
    ns = "http://purl.oclc.org/ooxml/wordprocessingml/main"
    body = (
        f'<mc:AlternateContent xmlns:mc="{docx_reader.MC_NAMESPACE}">'
        '<mc:Choice Requires="w">' + paragraph("正文") + "</mc:Choice>"
        "<mc:Fallback>" + paragraph("重复内容") + "</mc:Fallback></mc:AlternateContent>"
    )
    extra = {
        "word/header1.xml": f'<w:hdr xmlns:w="{ns}">{paragraph("页眉")}</w:hdr>',
        "word/footnotes.xml": f'<w:footnotes xmlns:w="{ns}">'
        f'<w:footnote w:type="separator">{paragraph("跳过分隔符")}</w:footnote>'
        f'<w:footnote w:id="1">{paragraph("脚注内容")}</w:footnote></w:footnotes>',
        "word/comments.xml": f'<w:comments xmlns:w="{ns}">{paragraph("未包含批注")}</w:comments>',
        "word/_rels/document.xml.rels": '<Relationship Target="https://example.com/private"/>',
        "../../outside.txt": "no archive member is ever extracted",
    }
    (tmp_path / "notes.docx").write_bytes(docx_bytes(body, extra=extra, namespace=ns))
    payload, _ = await execute(tmp_path, "read_file", {"path": "notes.docx"})
    text = success(payload)["content"]
    assert text.startswith("正文") and "页眉" in text and "脚注内容" in text
    assert all(value not in text for value in ["重复内容", "跳过分隔符", "未包含批注", "https://"])
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.docx"]


async def test_docx_pages_use_extracted_utf8_offsets_even_beyond_compressed_source_size(tmp_path):
    expected = "中😀文内容\n" * 150
    raw = docx_bytes(paragraph(expected))
    (tmp_path / "long.docx").write_bytes(raw)
    assert len(expected.encode()) > len(raw)
    offset, chunks = 0, []
    while True:
        payload, _ = await execute(
            tmp_path,
            "read_file",
            {
                "path": "long.docx",
                "byte_offset": offset,
                "max_bytes": 127,
            },
        )
        data = success(payload)
        chunks.append(data["content"])
        assert data["bytes_read"] == len(data["content"].encode())
        if data["eof"]:
            assert data["next_offset"] is None
            break
        assert data["next_offset"] > offset
        offset = data["next_offset"]
    assert "".join(chunks) == expected
    for bad_offset in [1, len(expected.encode()) + 1]:
        payload, result = await execute(
            tmp_path,
            "read_file",
            {
                "path": "long.docx",
                "byte_offset": bad_offset,
            },
        )
        failure(payload, result, "invalid_offset", tmp_path)


async def test_empty_docx_and_json_output_budget(tmp_path):
    (tmp_path / "empty.docx").write_bytes(docx_bytes(""))
    payload, _ = await execute(tmp_path, "read_file", {"path": "empty.docx"})
    assert success(payload)["content"] == "" and payload["data"]["eof"]
    (tmp_path / "escaped.docx").write_bytes(docx_bytes(paragraph('"' * 40_000)))
    payload, _ = await execute(tmp_path, "read_file", {"path": "escaped.docx", "max_bytes": 32768})
    assert "output_limit" in success(payload)["truncation_reasons"]
    assert payload["truncated"] and payload["data"]["next_offset"] > 0


@pytest.mark.parametrize(
    "raw",
    [
        b"not a zip",
        b"PK\x03\x04broken",
        docx_bytes("", raw=b"<broken"),
        docx_bytes("", raw=b"<document><body>Not WordprocessingML</body></document>"),
    ],
)
async def test_corrupt_or_spoofed_docx_returns_structured_error(tmp_path, raw):
    (tmp_path / "bad.docx").write_bytes(raw)
    payload, result = await execute(tmp_path, "read_file", {"path": "bad.docx"})
    failure(payload, result, "invalid_document", tmp_path)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
async def test_dtd_and_entities_are_rejected_without_file_or_network_access(tmp_path, encoding):
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        '<!DOCTYPE document [<!ENTITY x SYSTEM "file:///private/secret">]>'
        f'<w:document xmlns:w="{WORD}"><w:body>{paragraph("&x;")}</w:body></w:document>'
    ).encode(encoding)
    (tmp_path / "unsafe.docx").write_bytes(docx_bytes("", raw=xml))
    payload, result = await execute(tmp_path, "read_file", {"path": "unsafe.docx"})
    failure(payload, result, "unsafe_document", tmp_path)


@pytest.mark.parametrize(
    "limit",
    [
        "MAX_SOURCE_BYTES",
        "MAX_PART_BYTES",
        "MAX_XML_BYTES",
        "MAX_TEXT_BYTES",
        "MAX_NODES",
        "MAX_DEPTH",
        "MAX_ENTRIES",
    ],
)
async def test_archive_xml_and_text_budgets_are_enforced(tmp_path, monkeypatch, limit):
    raw = docx_bytes(paragraph("bounded text"), extra={"unused": b"never extracted"})
    (tmp_path / "large.docx").write_bytes(raw)
    monkeypatch.setattr(docx_reader, limit, 1)
    payload, result = await execute(tmp_path, "read_file", {"path": "large.docx"})
    failure(payload, result, "document_limit_exceeded", tmp_path)


async def test_docx_symlink_and_concurrent_change_still_use_workspace_guards(tmp_path, monkeypatch):
    path = tmp_path / "file.docx"
    path.write_bytes(docx_bytes(paragraph("original")))
    (tmp_path / "link.docx").symlink_to(path)
    payload, result = await execute(tmp_path, "read_file", {"path": "link.docx"})
    failure(payload, result, "path_not_allowed", tmp_path)
    original = files.extract_docx

    def changed(descriptor, ctx):
        result = original(descriptor, ctx)
        path.write_bytes(b"replaced")
        return result

    monkeypatch.setattr(files, "extract_docx", changed)
    payload, result = await execute(tmp_path, "read_file", {"path": "file.docx"})
    failure(payload, result, "file_changed", tmp_path)


def test_cancellation_is_checked_during_xml_parse_and_never_converted_to_success(
    tmp_path, monkeypatch
):
    path = tmp_path / "file.docx"
    path.write_bytes(docx_bytes(paragraph("content") * 500))
    calls = 0

    def cancel_while_parsing(self):
        nonlocal calls
        calls += 1
        if calls == 25:
            raise asyncio.CancelledError

    monkeypatch.setattr(ToolContext, "check_cancelled", cancel_while_parsing)
    descriptor = os.open(path, os.O_RDONLY)
    try:
        with pytest.raises(asyncio.CancelledError):
            docx_reader.extract_docx(descriptor, context(tmp_path))
    finally:
        os.close(descriptor)
    assert calls == 25


def test_old_binary_attachment_metadata_uses_current_docx_reader_without_rewriting_history():
    file = {
        "name": "会议.docx",
        "path": "uploads/old/会议.docx",
        "size_bytes": 123,
        "content_type": "application/octet-stream",
        "readable_text": False,
    }
    message = {"role": "user", "content": [{"type": "text", "text": "总结附件"}]}
    value = with_attachment_context(message, [file])
    assert '"read_format":"docx"' in value["content"][-1]["text"]
    assert "即使 readable_text=false 也应读取" in value["content"][-1]["text"]
    assert file["readable_text"] is False and len(message["content"]) == 1
