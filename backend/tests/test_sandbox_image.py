"""The image must ship the same bounded decoder tested on the host."""

import shlex
from pathlib import Path

from PIL import __version__ as pillow_version
from pypdf import __version__ as pypdf_version


def test_every_docker_copy_input_is_in_the_confined_build_context():
    backend = Path(__file__).resolve().parents[1]
    allowed = {
        line[1:].rstrip("/")
        for line in (backend / ".dockerignore").read_text().splitlines()
        if line.startswith("!")
    }
    dockerfile = (backend / "sandbox/Dockerfile").read_text().replace("\\\n", " ")
    sources = []
    for line in dockerfile.splitlines():
        fields = shlex.split(line, comments=True)
        if fields and fields[0] == "COPY":
            sources.extend(fields[1:-1])
    assert sources
    for source in sources:
        assert (backend / source).is_file(), source
        assert source in allowed, f"{source} is excluded by .dockerignore"
    assert not allowed.intersection({".env", "data", "workspace", ".venv"})


def test_sandbox_pillow_pin_matches_the_regression_test_environment():
    requirements = Path(__file__).resolve().parents[1] / "sandbox/ocr-requirements.txt"
    assert f"Pillow=={pillow_version}" in requirements.read_text().splitlines()


def test_sandbox_pdf_pin_matches_the_regression_test_environment():
    dockerfile = Path(__file__).resolve().parents[1] / "sandbox/Dockerfile"
    installs = [
        shlex.split(line)
        for line in dockerfile.read_text().splitlines()
        if line.startswith("RUN python -m pip install ")
    ]
    assert any(f"pypdf=={pypdf_version}" in cmd for cmd in installs)
