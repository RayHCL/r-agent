"""Real image/PDF decoding with a deterministic inference boundary."""

import asyncio
import base64
import io
import json
import struct
import sys
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError

from app import ocr_tools, sandbox_worker
from app.config import Settings
from app.ocr_config import OCRConfig
from app.ocr_tools import OCRInput, _ocr_file, _recognize
from app.tool_context import ToolContext
from app.tools import ToolFailure, default_tools


def picture(format="PNG", size=(240, 100)):
    stream = io.BytesIO()
    Image.new("RGB", size, "white").save(stream, format=format)
    return stream.getvalue()


def scanned_pdf(pages=2):
    stream = io.BytesIO()
    images = [Image.new("RGB", (240, 100), "white") for _ in range(pages)]
    images[0].save(stream, format="PDF", save_all=True, append_images=images[1:])
    return stream.getvalue()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    context = ToolContext("owner", "session", "run", "call", workspace)
    calls = []

    def recognize(path, config, ctx):
        ctx.check_cancelled()
        with Image.open(path) as image:
            calls.append((image.size, config))
        return {
            "content": "第一行\nSECOND LINE",
            "line_count": 2,
            "mean_confidence": 0.98,
            "filtered_lines": 0,
        }

    monkeypatch.setattr(ocr_tools, "_recognize", recognize)

    def run(path="image.png", config=None, **kwargs):
        return _ocr_file(
            OCRInput(path=path, **kwargs),
            context,
            config or OCRConfig(),
            cache_root=tmp_path / "cache",
        )

    (workspace / "image.png").write_bytes(picture())
    return workspace, context, calls, run


@pytest.mark.parametrize(
    "extension,format", [("png", "PNG"), ("jpg", "JPEG"), ("webp", "WEBP"), ("bmp", "BMP")]
)
def test_images_are_decoded_on_demand(setup, extension, format):
    workspace, _, calls, run = setup
    (workspace / f"image.{extension}").write_bytes(picture(format))
    result = run(f"image.{extension}")
    assert len(calls) == 1
    assert result.data["content"] == "第一行\nSECOND LINE"
    assert result.data["page_count"] == 1 and result.data["document_eof"]
    assert result.data["next_page"] is None and not result.truncated


def test_bmp_rle_delta_cannot_expand_past_declared_pixels(setup, monkeypatch):
    from PIL import BmpImagePlugin

    workspace, _, _, run = setup
    width = 10_000
    # Capped regression for CVE-2026-96638: only 10k declared pixels, but an
    # out-of-bounds delta previously allocated 1.5 MB. Never allocate an OOM PoC.
    payload = b"\x00\x02\x00\x00\x00\x96\x00\x01"
    palette = b"".join(bytes([i, i, i, 0]) for i in range(256))
    offset = 14 + 40 + len(palette)
    bmp = struct.pack("<2sIHHI", b"BM", offset + len(payload), 0, 0, offset)
    bmp += struct.pack("<IiiHHIIiiII", 40, width, 1, 1, 8, 1, len(payload), 0, 0, 256, 0)
    (workspace / "rle.bmp").write_bytes(bmp + palette + payload)
    raw_sizes = []
    original = BmpImagePlugin.BmpRleDecoder.set_as_raw

    def track(self, data, *args):
        raw_sizes.append(len(data))
        return original(self, data, *args)

    monkeypatch.setattr(BmpImagePlugin.BmpRleDecoder, "set_as_raw", track)
    try:
        run("rle.bmp")
    except ToolFailure as error:
        assert error.code == "invalid_image"
    assert all(size <= width for size in raw_sizes)


def test_unsupported_formats_are_not_dispatched_to_image_plugins(setup, monkeypatch):
    workspace, _, _, run = setup
    (workspace / "renamed.png").write_bytes(picture("GIF"))
    from PIL import GifImagePlugin

    monkeypatch.setattr(
        GifImagePlugin.GifImageFile, "_open", lambda self: pytest.fail("GIF parser reached")
    )
    with pytest.raises(ToolFailure) as error:
        run("renamed.png")
    assert error.value.code == "invalid_image"


def test_pdf_reads_only_requested_page_and_continues_text_without_inference(setup):
    workspace, _, calls, run = setup
    (workspace / "scan.pdf").write_bytes(scanned_pdf(3))
    first = run("scan.pdf", page=2, max_bytes=4).data
    assert first["page_count"] == 3 and first["page"] == 2
    assert first["content"] == "第" and first["next_offset"] == 3
    assert not first["eof"] and first["next_page"] is None
    rest = run("scan.pdf", page=2, result_id=first["result_id"], byte_offset=3).data
    assert first["content"] + rest["content"] == "第一行\nSECOND LINE"
    assert rest["next_page"] == 3 and not rest["document_eof"]
    assert len(calls) == 1
    last = run("scan.pdf", page=3).data
    assert len(calls) == 2 and last["document_eof"]


def test_unchanged_page_reuses_cache_and_changed_source_rejects_cursor(setup):
    workspace, _, calls, run = setup
    first = run().data
    assert run().data == first and len(calls) == 1
    (workspace / "image.png").write_bytes(picture(size=(100, 50)))
    with pytest.raises(ToolFailure, match="changed") as error:
        run(result_id=first["result_id"], byte_offset=3)
    assert error.value.code == "ocr_result_changed"
    assert len(calls) == 1


def test_config_change_and_lost_cache_never_silently_recompute_continuation(setup, tmp_path):
    _, _, calls, run = setup
    first = run().data
    with pytest.raises(ToolFailure) as error:
        run(config=OCRConfig(dpi=200), result_id=first["result_id"])
    assert error.value.code == "ocr_result_changed"
    for file in (tmp_path / "cache").iterdir():
        file.unlink()
    with pytest.raises(ToolFailure) as error:
        run(result_id=first["result_id"], byte_offset=3)
    assert error.value.code == "ocr_result_expired" and len(calls) == 1


@pytest.mark.parametrize(
    "path,code",
    [
        ("../image.png", "path_not_allowed"),
        ("/etc/passwd", "path_not_allowed"),
        ("missing.png", "file_not_found"),
        ("test.docx", "unsupported_file"),
    ],
)
def test_path_and_format_boundaries(setup, path, code):
    _, _, calls, run = setup
    with pytest.raises(ToolFailure) as error:
        run(path)
    assert error.value.code == code and not calls


def test_symlink_and_file_size_boundaries(setup, monkeypatch):
    workspace, _, calls, run = setup
    (workspace / "link.png").symlink_to(workspace / "image.png")
    with pytest.raises(ToolFailure) as error:
        run("link.png")
    assert error.value.code == "path_not_allowed"
    monkeypatch.setattr(ocr_tools, "MAX_SOURCE_BYTES", 10)
    with pytest.raises(ToolFailure) as error:
        run()
    assert error.value.code == "document_limit" and not calls


def test_limits_and_invalid_pages_precede_inference(setup):
    workspace, _, calls, run = setup
    (workspace / "scan.pdf").write_bytes(scanned_pdf(2))
    for kwargs, code in [
        ({"page": 3}, "invalid_page"),
        ({"config": OCRConfig(max_pages=1)}, "ocr_page_limit"),
        ({"config": OCRConfig(max_pixels=100000, dpi=300)}, "ocr_pixel_limit"),
    ]:
        with pytest.raises(ToolFailure) as error:
            run("scan.pdf", **kwargs)
        assert error.value.code == code
    with pytest.raises(ToolFailure) as error:
        run(page=2)
    assert error.value.code == "invalid_page" and not calls


@pytest.mark.parametrize("extension,code", [("png", "invalid_image"), ("pdf", "invalid_document")])
def test_corrupt_files_produce_structured_errors(setup, extension, code):
    workspace, _, calls, run = setup
    (workspace / f"bad.{extension}").write_bytes(b"private malformed document")
    with pytest.raises(ToolFailure) as error:
        run(f"bad.{extension}")
    assert error.value.code == code and "private" not in str(error.value) and not calls


def test_animated_image_is_not_silently_reduced_to_first_frame(setup):
    workspace, _, calls, run = setup
    Image.new("RGB", (40, 40), "red").save(
        workspace / "animated.png",
        save_all=True,
        append_images=[Image.new("RGB", (40, 40), "blue")],
        duration=100,
    )
    with pytest.raises(ToolFailure) as error:
        run("animated.png")
    assert error.value.code == "unsupported_file" and not calls


def test_transparent_background_is_white_for_recognition(setup, monkeypatch):
    workspace, _, _, run = setup
    image = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    image.putpixel((50, 50), (0, 0, 0, 255))
    image.save(workspace / "transparent.png")

    def recognize(path, config, context):
        with Image.open(path) as raster:
            assert raster.getpixel((0, 0)) == (255, 255, 255)
            assert raster.getpixel((50, 50)) == (0, 0, 0)
        return {"content": "text", "line_count": 1, "mean_confidence": 0.9, "filtered_lines": 0}

    monkeypatch.setattr(ocr_tools, "_recognize", recognize)
    assert run("transparent.png").data["content"] == "text"


def test_output_limits_utf8_offset_and_empty_page(setup, monkeypatch):
    _, _, _, run = setup
    first = run().data
    for offset in (1, 100):
        with pytest.raises(ToolFailure) as error:
            run(result_id=first["result_id"], byte_offset=offset)
        assert error.value.code == "invalid_offset"
    monkeypatch.setattr(ocr_tools, "MAX_CACHE_BYTES", 1)
    with pytest.raises(ToolFailure) as error:
        run(config=OCRConfig(dpi=200))
    assert error.value.code == "ocr_cache_limit"


def test_disable_and_cancellation_prevent_inference(setup):
    _, context, calls, run = setup
    with pytest.raises(ToolFailure) as error:
        run(config=OCRConfig(enabled=False))
    assert error.value.code == "ocr_disabled"
    context.cancel()
    with pytest.raises(asyncio.CancelledError):
        run()
    assert not calls


def test_worker_config_is_trusted_and_not_model_arguments(tmp_path, monkeypatch):
    def encode(value):
        return base64.b64encode(json.dumps(value).encode()).decode()

    invalid = sandbox_worker._execute(
        "ocr_file",
        encode({"path": "image.png", "engine": "shell"}),
        tmp_path,
    )
    assert invalid["error"]["code"] == "invalid_arguments"
    disabled = sandbox_worker._execute("ocr_file", encode({"path": "x.png"}), tmp_path)
    assert disabled["error"]["code"] == "ocr_disabled"
    malformed = sandbox_worker._execute("ocr_file", encode({"path": "x.png"}), tmp_path, "@@@")
    assert malformed["error"]["code"] == "invalid_arguments"


def test_paddle_adapter_local_models_cpu_and_confidence(tmp_path, monkeypatch):
    config = OCRConfig(min_confidence=0.8)
    for name in (config.detection_model, config.recognition_model):
        (tmp_path / name).mkdir()
        (tmp_path / name / "inference.yml").write_text("model")
    monkeypatch.setattr(ocr_tools, "MODEL_ROOT", tmp_path)
    options = []

    class Engine:
        def __init__(self, **kwargs):
            options.append(kwargs)

        def predict(self, path):
            yield SimpleNamespace(
                json={"res": {"rec_texts": ["确定", "模糊"], "rec_scores": [0.99, 0.4]}}
            )

    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(PaddleOCR=Engine))
    context = ToolContext("owner", "session", "run", "call", tmp_path)
    result = _recognize(tmp_path / "page.png", config, context)
    assert result == {
        "content": "确定",
        "line_count": 1,
        "mean_confidence": 0.99,
        "filtered_lines": 1,
    }
    assert options[0]["device"] == "cpu" and not options[0]["use_doc_unwarping"]
    assert options[0]["text_detection_model_dir"] == str(tmp_path / config.detection_model)


def test_missing_model_is_actionable_and_does_not_download(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_tools, "MODEL_ROOT", tmp_path)
    with pytest.raises(ToolFailure) as error:
        _recognize(tmp_path / "page.png", OCRConfig(), ToolContext("o", "s", "r", "c", tmp_path))
    assert error.value.code == "ocr_model_missing"


def test_empty_result_and_json_escaping_remain_bounded(setup, monkeypatch):
    _, _, _, run = setup

    def recognize(path, config, context):
        return {"content": "", "line_count": 0, "mean_confidence": None, "filtered_lines": 2}

    monkeypatch.setattr(ocr_tools, "_recognize", recognize)
    empty = run().data
    assert empty["content"] == "" and empty["document_eof"] and empty["mean_confidence"] is None
    assert empty["filtered_lines"] == 2 and empty["limitations"]

    def large(path, config, context):
        return {
            "content": "\x01" * 40000,
            "line_count": 1,
            "mean_confidence": 0.9,
            "filtered_lines": 0,
        }

    monkeypatch.setattr(ocr_tools, "_recognize", large)
    page = run(config=OCRConfig(dpi=200), max_bytes=32768)
    encoded = sandbox_worker._serialize(
        {"ok": True, "data": page.data, "truncated": page.truncated}
    )
    assert len(encoded.encode()) < 65536
    assert json.loads(encoded)["ok"] and page.data["next_offset"] > 0
    assert "output_limit" in page.data["truncation_reasons"]


def test_cancelled_recognition_never_publishes_cache(setup, tmp_path, monkeypatch):
    _, context, _, run = setup

    def recognize(*_):
        context.cancel()
        return {"content": "partial", "line_count": 1, "mean_confidence": 0.9, "filtered_lines": 0}

    monkeypatch.setattr(ocr_tools, "_recognize", recognize)
    with pytest.raises(asyncio.CancelledError):
        run()
    assert not list((tmp_path / "cache").glob("*.json"))


def test_config_from_environment_and_disable_hides_tool(monkeypatch):
    monkeypatch.setenv("R_AGENT_OCR__ENABLED", "false")
    monkeypatch.setenv("R_AGENT_OCR__DPI", "200")
    settings = Settings()
    assert not settings.ocr.enabled and settings.ocr.dpi == 200
    assert "ocr_file" not in {
        tool.name for tool in default_tools(ocr_enabled=False).list_definitions()
    }
    with pytest.raises(ValidationError):
        OCRConfig(recognition_model="../../private")
    with pytest.raises(ValidationError):
        OCRInput(path="x.png", byte_offset=1)
    with pytest.raises(ValidationError, match="budget"):
        Settings(ocr=OCRConfig(timeout_seconds=300), opensandbox_timeout_seconds=300)
