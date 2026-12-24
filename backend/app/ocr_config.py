"""Trusted OCR deployment configuration, frozen into the sandbox Run snapshot."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OCRConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    engine: Literal["paddleocr"] = "paddleocr"
    detection_model: str = Field(default="PP-OCRv5_mobile_det", pattern=r"^[A-Za-z0-9_-]{1,80}$")
    recognition_model: str = Field(default="PP-OCRv5_mobile_rec", pattern=r"^[A-Za-z0-9_-]{1,80}$")
    dpi: int = Field(default=150, ge=72, le=300)
    max_pixels: int = Field(default=12_000_000, ge=100_000, le=24_000_000)
    max_pages: int = Field(default=200, ge=1, le=1000)
    timeout_seconds: float = Field(default=120, gt=0, le=300, allow_inf_nan=False)
    cpu_threads: int = Field(default=1, ge=1, le=4)
    min_confidence: float = Field(default=0.0, ge=0, le=1, allow_inf_nan=False)
