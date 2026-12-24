# Build from backend/: docker build -f sandbox/Dockerfile -t r-agent-tools:local .
# OpenSandbox injects and starts execd. This image only supplies the file worker.
FROM python:3.12-slim

RUN python -m pip install --no-cache-dir 'pydantic>=2.10,<3' 'jsonschema>=4,<5' 'pypdf==7.4.2'
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libglib2.0-0 libgl1 \
    && rm -rf /var/lib/apt/lists/*
COPY sandbox/ocr-requirements.txt /tmp/ocr-requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/ocr-requirements.txt
# Download only during build. Runtime sandboxes retain their deny-all network policy.
ENV PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True PADDLE_PDX_MODEL_SOURCE=BOS OMP_NUM_THREADS=1
COPY sandbox/prepare_ocr.py /tmp/prepare_ocr.py
RUN python /tmp/prepare_ocr.py && rm -rf /root/.paddlex /tmp/prepare_ocr.py

# The adapter uses `/usr/local/bin/python -I -m app.sandbox_worker`. Installing in
# system site-packages lets isolated mode exclude the untrusted working directory
# and PYTHONPATH; a session containing its own `app/` cannot replace the worker.
COPY app/__init__.py app/contracts.py app/errors.py app/tools.py \
     app/tool_context.py app/file_access.py app/file_tools.py app/docx_reader.py app/sandbox_worker.py \
     app/document_formats.py app/document_support.py app/office_readers.py app/pdf_reader.py \
    app/ocr_config.py app/ocr_tools.py app/schema_validator_worker.py \
     /usr/local/lib/python3.12/site-packages/app/

RUN mkdir -p /workspace
WORKDIR /workspace
CMD ["sleep", "infinity"]
