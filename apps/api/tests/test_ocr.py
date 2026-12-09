"""OCR: availability is honest, output is bounded, and scanned PDFs are read.

The unit tests substitute the engine so the pipeline is testable without a
binary. The integration tests are skipped where Tesseract is not installed and
run in CI, where the API image and the workflow install it.
"""

from __future__ import annotations

import io

import pytest
from app.core.config import get_settings
from app.modules.analysis.extraction import extract_sections
from app.services import ocr
from PIL import Image, ImageDraw, ImageFont


def _settings(**overrides: object):
    return get_settings().model_copy(update=overrides)


def _png(text: str = "", size: tuple[int, int] = (900, 320)) -> bytes:
    image = Image.new("RGB", size, "white")
    if text:
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=72)
        draw.text((30, 90), text, fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class _FakeEngine:
    def __init__(self, text: str = "  RECOGNISED TEXT  ") -> None:
        self.text = text
        self.calls: list[dict[str, object]] = []

    def get_tesseract_version(self) -> str:
        return "5.0.0"

    def image_to_string(self, image: object, **kwargs: object) -> str:
        self.calls.append(kwargs)
        return self.text


def test_disabled_ocr_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr, "engine_available", lambda: True)
    result = ocr.ocr_image(_png(), _settings(memory_ocr_enabled=False))
    assert result.text == ""
    assert "disabled" in (result.reason or "")


def test_missing_engine_is_reported_not_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr, "engine_available", lambda: False)
    result = ocr.ocr_image(_png(), _settings())
    assert result.text == ""
    assert "not installed" in (result.reason or "")


def test_engine_output_is_stripped_and_parameters_are_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeEngine()
    monkeypatch.setattr(ocr, "pytesseract", fake)
    monkeypatch.setattr(ocr, "engine_available", lambda: True)
    result = ocr.ocr_image(
        _png(), _settings(memory_ocr_language="deu", memory_ocr_timeout_seconds=12.0)
    )
    assert result.text == "RECOGNISED TEXT"
    assert fake.calls == [{"lang": "deu", "timeout": 12.0}]


def test_engine_failure_is_empty_not_an_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken(_FakeEngine):
        def image_to_string(self, image: object, **kwargs: object) -> str:
            raise RuntimeError("tesseract timed out")

    monkeypatch.setattr(ocr, "pytesseract", _Broken())
    monkeypatch.setattr(ocr, "engine_available", lambda: True)
    result = ocr.ocr_image(_png(), _settings())
    assert result.text == ""
    assert "no readable text" in (result.reason or "")


def test_pixel_ceiling_refuses_the_image_before_recognition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeEngine()
    monkeypatch.setattr(ocr, "pytesseract", fake)
    monkeypatch.setattr(ocr, "engine_available", lambda: True)
    result = ocr.ocr_image(
        _png(size=(1200, 1200)), _settings(memory_ocr_max_pixels=1_000_000)
    )
    assert result.text == ""
    assert "too large" in (result.reason or "")
    assert fake.calls == []


needs_tesseract = pytest.mark.skipif(
    not ocr.engine_available(), reason="Tesseract is not installed in this environment"
)


@needs_tesseract
def test_real_ocr_reads_rendered_text() -> None:
    result = ocr.ocr_image(_png("STUDYOS REGRESSION 42"))
    assert "STUDYOS" in result.text.upper()
    assert "42" in result.text


@needs_tesseract
def test_scanned_pdf_is_ocred_with_a_real_page_locator() -> None:
    pdf = io.BytesIO()
    Image.open(io.BytesIO(_png("QUASAR FINDINGS"))).save(pdf, format="PDF")
    result = extract_sections("scan.pdf", "application/pdf", pdf.getvalue())
    assert result.unsupported_reason is None
    assert result.sections
    assert result.sections[0].page_start == 1
    assert "QUASAR" in " ".join(section.text for section in result.sections).upper()
    assert any("OCR" in warning for warning in result.warnings)
