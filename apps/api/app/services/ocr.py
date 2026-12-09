"""Optional OCR for images and scanned PDF pages.

The engine is the external ``tesseract`` binary, reached through ``pytesseract``.
It is not assumed to exist: availability is detected once and cached, and a
deployment without it records a clear ``UNSUPPORTED`` ingestion state instead of
pretending an image was read. When it is present, recognised text is ordinary
untrusted document text — it reaches the model inside the same data envelope as
any other extracted paragraph.

Two bounds matter here. A page/image is refused before recognition when its
pixel count would blow up memory, and PDF rendering is capped at a configured
number of pages so a 900-page scan cannot occupy a worker indefinitely. OCR can
also be wrong; callers attach a warning saying so, because recognised text is
not a transcript.
"""

from __future__ import annotations

import io
import shutil
from dataclasses import dataclass
from functools import lru_cache

from app.core.config import Settings, get_settings
from app.core.logging import logger

try:  # Import is optional: no engine, no OCR module failure.
    import pytesseract
except ImportError:  # pragma: no cover - exercised only without the package
    pytesseract = None


OCR_WARNING = "Text was produced by OCR and may contain recognition errors."


@dataclass(frozen=True, slots=True)
class OcrText:
    """Recognised text plus the reason it may be empty."""

    text: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class OcrPage:
    page_number: int
    text: str


@dataclass(frozen=True, slots=True)
class OcrPages:
    pages: tuple[OcrPage, ...]
    reason: str | None = None


@lru_cache(maxsize=1)
def engine_available() -> bool:
    """Whether a working Tesseract binary can be reached.

    Cached because each probe spawns a process. Tests that substitute the
    engine must call ``engine_available.cache_clear()``.
    """
    if pytesseract is None:
        return False
    if shutil.which("tesseract") is None:
        return False
    try:
        pytesseract.get_tesseract_version()
    except Exception:  # noqa: BLE001 - any probe failure means "unavailable"
        return False
    return True


def _unavailable_reason(settings: Settings) -> str | None:
    if not settings.memory_ocr_enabled:
        return "OCR is disabled in this deployment."
    if not engine_available():
        return (
            "The OCR engine is not installed in this deployment, so no text was "
            "recognised from the image."
        )
    return None


def _recognize(image: object, settings: Settings) -> str:
    assert pytesseract is not None
    try:
        text = pytesseract.image_to_string(
            image,
            lang=settings.memory_ocr_language,
            timeout=settings.memory_ocr_timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - recognition failure is a state
        logger.warning("ocr_failed", extra={"error_type": type(exc).__name__})
        return ""
    return str(text).strip()


def ocr_image(data: bytes, settings: Settings | None = None) -> OcrText:
    """Recognise text in one encoded image, or explain why it is empty."""
    config = settings or get_settings()
    reason = _unavailable_reason(config)
    if reason is not None:
        return OcrText("", reason)
    try:
        from PIL import Image, UnidentifiedImageError

        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width * height > config.memory_ocr_max_pixels:
                return OcrText("", "The image is too large to OCR safely.")
            text = _recognize(image, config)
    except (UnidentifiedImageError, OSError, ValueError):
        return OcrText("", "The image could not be decoded.")
    except Exception as exc:  # noqa: BLE001 - e.g. Pillow's decompression-bomb guard
        logger.warning("ocr_image_rejected", extra={"error_type": type(exc).__name__})
        return OcrText("", "The image could not be decoded safely.")
    if not text:
        return OcrText("", "OCR found no readable text in the image.")
    return OcrText(text)


def ocr_pdf_pages(data: bytes, settings: Settings | None = None) -> OcrPages:
    """Render and recognise scanned PDF pages that carry no text layer."""
    config = settings or get_settings()
    reason = _unavailable_reason(config)
    if reason is not None:
        return OcrPages((), reason)
    try:
        import pypdfium2 as pdfium
    except ImportError:  # pragma: no cover - dependency is pinned
        return OcrPages((), "PDF rendering is not installed in this deployment.")
    try:
        document = pdfium.PdfDocument(data)
    except Exception:  # noqa: BLE001 - unreadable PDF is a recorded state
        return OcrPages((), "The PDF could not be opened for OCR.")
    pages: list[OcrPage] = []
    skipped_large = 0
    total = len(document)
    try:
        limit = min(total, config.memory_ocr_max_pages)
        for index in range(limit):
            page = document[index]
            try:
                bitmap = page.render(scale=2.0)
                if bitmap.width * bitmap.height > config.memory_ocr_max_pixels:
                    skipped_large += 1
                    logger.warning(
                        "ocr_pdf_page_too_large", extra={"page": index + 1}
                    )
                    continue
                image = bitmap.to_pil()
                text = _recognize(image, config)
                if text:
                    pages.append(OcrPage(page_number=index + 1, text=text))
            except Exception as exc:  # noqa: BLE001 - per-page failure is skipped
                logger.warning(
                    "ocr_pdf_page_failed",
                    extra={"page": index + 1, "error_type": type(exc).__name__},
                )
            finally:
                try:
                    page.close()
                except Exception:  # pragma: no cover - best effort cleanup
                    pass
    finally:
        document.close()
    if not pages:
        if skipped_large:
            return OcrPages(
                (),
                "The PDF pages were too large to OCR safely.",
            )
        return OcrPages((), "OCR found no readable text in the PDF.")
    reason = None
    if total > config.memory_ocr_max_pages:
        reason = (
            f"Only the first {config.memory_ocr_max_pages} pages were OCR'd; "
            "the PDF has more pages."
        )
    if skipped_large:
        extra = f"{skipped_large} page(s) were too large to OCR."
        reason = f"{reason} {extra}" if reason else extra
    return OcrPages(tuple(pages), reason)
