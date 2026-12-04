"""Lazy, memory-bounded OCR abstraction using Apache-2.0 RapidOCR."""

import io
from threading import Lock
from typing import Any, Protocol

import structlog
from PIL import Image

logger = structlog.get_logger("docucentral.ocr")


class OCREngine(Protocol):
    """Protocol for image OCR returning (text, mean_confidence)."""

    def recognize_image_bytes(self, image_bytes: bytes) -> tuple[str, float | None]: ...


class RapidOCREngine:
    """Lazy singleton wrapper around rapidocr-onnxruntime to bound idle memory usage."""

    def __init__(self) -> None:
        self._engine: Any = None
        self._lock = Lock()

    def _get_engine(self) -> Any:
        if self._engine is None:
            with self._lock:
                if self._engine is None:
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-untyped]

                    self._engine = RapidOCR()
        return self._engine

    def recognize_image_bytes(self, image_bytes: bytes) -> tuple[str, float | None]:
        try:
            import numpy as np

            with Image.open(io.BytesIO(image_bytes)) as img:
                rgb = img.convert("RGB")
                arr = np.asarray(rgb)

            engine = self._get_engine()
            result, _ = engine(arr)
            if not result:
                return "", None
            lines: list[str] = []
            confs: list[float] = []
            for entry in result:
                if len(entry) >= 3:
                    text = str(entry[1]).strip()
                    conf = float(entry[2])
                    if text:
                        lines.append(text)
                        confs.append(conf)
            mean_conf = round(sum(confs) / len(confs), 4) if confs else None
            return "\n".join(lines), mean_conf
        except Exception as exc:
            logger.warning("ocr_failed", error=f"{type(exc).__name__}: {exc}")
            return "", None


_default_ocr = RapidOCREngine()


def get_ocr_engine() -> OCREngine:
    """Return shared lazy OCR engine."""
    return _default_ocr
