"""PDF text-layer extraction with pypdf's context-local parsing limits."""

import os
import zlib

from pypdf import PdfReader, apply_configuration
from pypdf.errors import LimitReachedError, PyPdfError

from app.document_support import (
    MAX_SOURCE_BYTES,
    MAX_TEXT_BYTES,
    TextOutput,
    document_limit,
    invalid_document,
)
from app.tools import ToolFailure

MAX_PAGES = 200
MAX_STREAM_BYTES = 2 * 1024 * 1024
MAX_TOTAL_STREAM_BYTES = 16 * 1024 * 1024
LIMITATIONS = [
    "Text layer only; no OCR. Pages without extractable text may be blank or scanned images.",
    "Reading order and table layout may differ. Images and annotations are omitted.",
    "Embedded files, JavaScript, links and external resources are never opened or executed.",
]


def extract_pdf(descriptor, context):
    context.check_cancelled()
    if os.fstat(descriptor).st_size > MAX_SOURCE_BYTES:
        raise document_limit()
    output, without_text, total_stream = TextOutput(context), [], 0
    visited_bytes = 0

    def visit_text(text, *_):
        nonlocal visited_bytes
        context.check_cancelled()
        visited_bytes += len(text.encode("utf-8"))
        if visited_bytes > MAX_TEXT_BYTES:
            raise document_limit()

    try:
        with (
            apply_configuration(
                maximum_declared_stream_length=MAX_SOURCE_BYTES,
                array_based_stream_maximum_output_length=MAX_STREAM_BYTES,
                zlib_maximum_output_length=MAX_STREAM_BYTES,
                lzw_maximum_output_length=MAX_STREAM_BYTES,
                run_length_maximum_output_length=MAX_STREAM_BYTES,
                jbig2_maximum_output_length=MAX_STREAM_BYTES,
                brotli_maximum_output_length=MAX_STREAM_BYTES,
                stream_decoding_work_maximum_length=MAX_TOTAL_STREAM_BYTES,
                stream_parsing_work_maximum_count=100_000,
                page_tree_maximum_entries=1000,
                page_tree_maximum_depth=32,
                array_maximum_element_count=100_000,
                dictionary_maximum_element_count=100_000,
                xform_maximum_invocations_per_extraction=128,
                jbig2dec_binary=None,
                disable_legacy_handling=True,
            ),
            os.fdopen(os.dup(descriptor), "rb") as stream,
        ):
            reader = PdfReader(
                stream,
                strict=True,
                root_object_recovery_limit=1000,
                xref_stream_maximum_entries=100_000,
            )
            if reader.is_encrypted:
                raise ToolFailure(
                    "encrypted_document", "Password-protected PDF files are not supported."
                )
            count = len(reader.pages)
            if count > MAX_PAGES:
                raise document_limit()
            for number, page in enumerate(reader.pages, 1):
                context.check_cancelled()
                contents = page.get_contents()
                size = len(contents.get_data()) if contents is not None else 0
                total_stream += size
                if size > MAX_STREAM_BYTES or total_stream > MAX_TOTAL_STREAM_BYTES:
                    raise document_limit()

                def visit(*_):
                    context.check_cancelled()

                text = (
                    page.extract_text(visitor_operand_before=visit, visitor_text=visit_text) or ""
                )
                if not text.strip():
                    without_text.append(number)
                output.add(f"[PDF page {number}/{count}]")
                output.add(
                    text.replace("\x00", "\ufffd")
                    if text.strip()
                    else "[No extractable text; this page may need OCR.]"
                )
            if not count or len(without_text) == count:
                raise ToolFailure(
                    "document_needs_ocr",
                    "No extractable text. This PDF may be scanned or blank; "
                    "use ocr_file if that tool is available.",
                )
            return output.bytes(), {
                "page_count": count,
                "pages_without_text": without_text,
                "limitations": LIMITATIONS,
            }
    except (LimitReachedError, RecursionError, MemoryError):
        raise document_limit() from None
    except (PyPdfError, ValueError, TypeError, KeyError, IndexError, OverflowError, zlib.error):
        raise invalid_document() from None
