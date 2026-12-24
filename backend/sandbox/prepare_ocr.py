"""Bake the two CPU OCR models into the image; no optional orientation/unwarp models."""

import hashlib
import json
import shutil
from pathlib import Path

from paddleocr import PaddleOCR

MODELS = ("PP-OCRv5_mobile_det", "PP-OCRv5_mobile_rec")
PaddleOCR(
    text_detection_model_name=MODELS[0],
    text_recognition_model_name=MODELS[1],
    use_doc_orientation_classify=False,
    use_doc_unwarping=False,
    use_textline_orientation=False,
    device="cpu",
    cpu_threads=1,
    enable_mkldnn=False,
)
root = Path("/opt/ocr/models")
root.mkdir(parents=True, exist_ok=True)
manifest = {}
for name in MODELS:
    source = Path.home() / ".paddlex/official_models" / name
    if not (source / "inference.yml").is_file():
        raise RuntimeError(f"Missing downloaded model: {name}")
    shutil.copytree(source, root / name)
    manifest[name] = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((root / name).glob("inference.*"))
    }
(root / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
