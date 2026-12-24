"""Current read_file capabilities, independent of persisted upload metadata."""

FORMATS = frozenset({"docx", "pdf", "xlsx", "pptx"})


def document_format(path: str) -> str | None:
    extension = path.rsplit(".", 1)[-1].casefold()
    return extension if extension in FORMATS else None
