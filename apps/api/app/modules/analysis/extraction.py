"""Best-effort text extraction from assignment resources.

The prompt requires the analysis layer to read at least PDF, DOCX, PPTX, CSV,
XLSX, TXT, MD and images. Text-like files are decoded directly; the OOXML family
(DOCX/PPTX/XLSX) is read with the standard library, because those formats are zip
archives of XML parts; PDF is read with ``pypdf``.

Images carry no extractable text here. OCR needs an external engine that is not a
dependency of this service, so an image is still shown to the student as a resource
and its filename and declared type reach the analyzer, but no text is invented for
it. That is stated rather than hidden, because a resource that was read but whose
content was not is materially different from one that was never opened.

Extracted document text is untrusted. It always reaches the model inside an
explicit data envelope, never as instructions.

Extraction never raises: an unreadable or hostile file is skipped rather than
failing the whole analysis.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePath
from xml.etree import ElementTree

from starlette.concurrency import run_in_threadpool

from app.core.config import Settings, get_settings
from app.core.logging import logger
from app.models import Document
from app.modules.analysis.input_builder import (
    MAX_DOCUMENT_CHARS,
    MAX_TOTAL_DOCUMENT_CHARS,
    document_text_kind,
)
from app.services.ocr import OCR_WARNING, ocr_image, ocr_pdf_pages
from app.storage import get_storage

#: OOXML namespaces, so XML parsing is namespace-aware rather than string-matched.
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

#: A zip bomb is bounded before anything is decompressed.
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_PARTS = 2_000


def _cell_text(value: str) -> str:
    return value.strip()


def _safe_open_zip(data: bytes) -> zipfile.ZipFile:
    archive = zipfile.ZipFile(io.BytesIO(data))
    infos = archive.infolist()
    if len(infos) > _MAX_PARTS:
        archive.close()
        raise ValueError("too many archive parts")
    if sum(info.file_size for info in infos) > _MAX_ARCHIVE_BYTES:
        archive.close()
        raise ValueError("archive expands to too much data")
    return archive


def _read_docx(data: bytes) -> str:
    """Paragraph and table text from a WordprocessingML package."""
    with _safe_open_zip(data) as archive:
        if "word/document.xml" not in archive.namelist():
            return ""
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    lines: list[str] = []
    for paragraph in root.iter(f"{_W}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{_W}t"))
        if text.strip():
            lines.append(text.strip())
    return "\n".join(lines)


def _read_pptx(data: bytes) -> str:
    """Text from every slide, in slide order, so the narrative is preserved."""
    with _safe_open_zip(data) as archive:
        names = [
            name
            for name in archive.namelist()
            if name.startswith("ppt/slides/slide") and name.endswith(".xml")
        ]

        # slide1.xml, slide2.xml ... slide10.xml sorts wrongly as plain strings.
        def slide_number(name: str) -> int:
            found = re.search(r"slide(\d+)\.xml", name)
            return int(found.group(1)) if found else 0

        names.sort(key=slide_number)
        chunks: list[str] = []
        for name in names:
            root = ElementTree.fromstring(archive.read(name))
            texts = [node.text for node in root.iter(f"{_A}t") if node.text]
            joined = " ".join(texts).strip()
            if joined:
                chunks.append(joined)
    return "\n\n".join(chunks)


def _read_xlsx(data: bytes) -> str:
    """Shared strings plus each sheet's cells.

    Sheet values are referenced by index into the shared string table, so a cell is
    emitted as its resolved text rather than a number that means nothing to a model.
    """
    with _safe_open_zip(data) as archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.iter(f"{_S}si"):
                shared.append("".join(node.text or "" for node in item.iter(f"{_S}t")))
        sheets = sorted(
            name
            for name in archive.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        chunks: list[str] = []
        for name in sheets:
            root = ElementTree.fromstring(archive.read(name))
            rows: list[str] = []
            for row in root.iter(f"{_S}row"):
                cells: list[str] = []
                for cell in row.iter(f"{_S}c"):
                    cell_type = cell.get("t")
                    value_node = cell.find(f"{_S}v")
                    inline = cell.find(f"{_S}is")
                    if inline is not None:
                        text = "".join(node.text or "" for node in inline.iter(f"{_S}t"))
                    elif value_node is None or value_node.text is None:
                        text = ""
                    elif cell_type == "s":
                        try:
                            text = shared[int(value_node.text)]
                        except (ValueError, IndexError):
                            text = ""
                    else:
                        text = value_node.text
                    cells.append(_cell_text(text))
                line = ", ".join(cell for cell in cells if cell)
                if line:
                    rows.append(line)
            if rows:
                chunks.append("\n".join(rows))
    return "\n\n".join(chunks)


def _read_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # An encrypted handout is common and still readable with an empty
            # password; a genuinely protected one is skipped rather than guessed at.
            try:
                reader.decrypt("")
            except Exception:  # noqa: BLE001 - any failure means "cannot read"
                return ""
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except (PdfReadError, ValueError, OSError, KeyError, IndexError, TypeError):
        return ""


def _read_csv(data: bytes) -> str:
    text = data.decode("utf-8", errors="ignore")
    reader = csv.reader(io.StringIO(text))
    return "\n".join(", ".join(_cell_text(cell) for cell in row) for row in reader)


def _read_plain(data: bytes) -> str:
    return data.decode("utf-8", errors="ignore")


#: extension -> reader. Anything absent stays metadata-only.
_READERS: dict[str, Callable[[bytes], str]] = {
    ".pdf": _read_pdf,
    ".docx": _read_docx,
    ".pptx": _read_pptx,
    ".xlsx": _read_xlsx,
    ".csv": _read_csv,
    ".txt": _read_plain,
    ".md": _read_plain,
    #: A text-like MIME type with no dedicated extension reader (JSON, TSV, ...).
    "text": _read_plain,
}


async def extract_texts(documents: Sequence[Document]) -> list[dict[str, str]]:
    """Return ``[{document_id, filename, text}]`` for resources that yield text.

    The budget is shared across documents so a folder of attachments cannot push the
    prompt past its character limit; documents are visited in the given order.
    """
    settings = get_settings()
    per_document_cap = min(MAX_DOCUMENT_CHARS, settings.analysis_max_input_chars)
    budget = min(MAX_TOTAL_DOCUMENT_CHARS, settings.analysis_max_input_chars)
    storage = get_storage()
    results: list[dict[str, str]] = []
    for document in documents:
        if budget <= 0:
            break
        kind = document_text_kind(document)
        if kind is None:
            continue
        try:
            raw = await run_in_threadpool(storage.read, document.storage_key)
            text = await run_in_threadpool(_READERS[kind], raw) if kind in _READERS else ""
        except (
            FileNotFoundError,
            OSError,
            ValueError,
            KeyError,
            IndexError,
            zipfile.BadZipFile,
            ElementTree.ParseError,
        ) as exc:
            logger.warning(
                "document_extraction_skipped",
                extra={
                    "document_id": str(document.id),
                    "kind": kind,
                    "error_type": type(exc).__name__,
                },
            )
            continue
        text = text.strip()
        if not text:
            logger.info(
                "document_extraction_empty",
                extra={"document_id": str(document.id), "kind": kind},
            )
            continue
        excerpt = text[: min(per_document_cap, budget)]
        budget -= len(excerpt)
        results.append(
            {
                "document_id": str(document.id),
                "filename": document.filename,
                "text": excerpt,
            }
        )
    return results


# ---------------------------------------------------------------------------
# Phase 12: structure-preserving extraction for the memory index.
#
# The flat readers above answer "what text is in this file?" for the analyzer.
# Retrieval needs more: which page, which slide, which heading, and where the
# text sits. These functions reuse the same readers and archive guards rather
# than adding a second parser, so a security fix to ``_safe_open_zip`` protects
# both paths.
# ---------------------------------------------------------------------------

#: Extensions the ingester can turn into sections without OCR.
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg"})
_ARCHIVE_EXTENSIONS = frozenset({".zip"})
_SOURCE_EXTENSIONS = frozenset(
    {
        ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".c", ".h", ".cpp", ".hpp",
        ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".sql", ".html",
        ".css", ".scss", ".json", ".yaml", ".yml", ".sh", ".toml", ".xml",
    }
)
_MARKDOWN_EXTENSIONS = frozenset({".md", ".markdown"})
_TEXT_EXTENSIONS = frozenset({".txt"})

KIND_PDF = "PDF"
KIND_DOCX = "DOCX"
KIND_PPTX = "PPTX"
KIND_XLSX = "XLSX"
KIND_CSV = "CSV"
KIND_MARKDOWN = "MARKDOWN"
KIND_TEXT = "TEXT"
KIND_SOURCE = "SOURCE"
KIND_IMAGE = "IMAGE"
KIND_ARCHIVE = "ARCHIVE"
KIND_UNSUPPORTED = "UNSUPPORTED"


@dataclass(frozen=True, slots=True)
class ExtractedSection:
    """One structural unit with a real locator inside the document."""

    ordinal: int
    heading: str | None
    level: int
    page_start: int | None
    page_end: int | None
    text: str
    #: The member path when this section came from an expanded archive. ``None``
    #: for an ordinary document, so a citation can say exactly where it read.
    source_path: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    kind: str
    sections: tuple[ExtractedSection, ...]
    unsupported_reason: str | None = None
    warnings: tuple[str, ...] = ()
    char_count: int = 0


def classify_document(filename: str, mime_type: str) -> str:
    """The ingestion kind of a file, from its extension.

    The extension is authoritative because the client's declared MIME type is
    not: a PDF renamed to ``.txt`` is decoded as text and produces nonsense.
    """
    lowered = filename.lower()
    if lowered.endswith(".pdf"):
        return KIND_PDF
    if lowered.endswith(".docx"):
        return KIND_DOCX
    if lowered.endswith(".pptx"):
        return KIND_PPTX
    if lowered.endswith(".xlsx"):
        return KIND_XLSX
    if lowered.endswith(".csv"):
        return KIND_CSV
    if lowered.endswith(tuple(_MARKDOWN_EXTENSIONS)):
        return KIND_MARKDOWN
    if lowered.endswith(tuple(_TEXT_EXTENSIONS)):
        return KIND_TEXT
    if lowered.endswith(tuple(_SOURCE_EXTENSIONS)):
        return KIND_SOURCE
    if lowered.endswith(tuple(_IMAGE_EXTENSIONS)):
        return KIND_IMAGE
    if lowered.endswith(tuple(_ARCHIVE_EXTENSIONS)):
        return KIND_ARCHIVE
    if mime_type.startswith("text/"):
        return KIND_TEXT
    return KIND_UNSUPPORTED


def _docx_sections(data: bytes) -> tuple[ExtractedSection, ...]:
    """Paragraphs grouped under Word heading styles.

    Heading detection reads ``w:pStyle``/``w:outlineLvl`` rather than guessing
    from font size, because the style is what the document actually declares.
    A document with no headings becomes one section, not zero.
    """
    with _safe_open_zip(data) as archive:
        if "word/document.xml" not in archive.namelist():
            return ()
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    body = root.find(f"{_W}body")
    paragraphs = list((body if body is not None else root).iter(f"{_W}p"))
    blocks: list[tuple[str | None, int, str]] = []
    for paragraph in paragraphs:
        text = "".join(node.text or "" for node in paragraph.iter(f"{_W}t")).strip()
        if not text:
            continue
        level = 0
        style = paragraph.find(f"{_W}pPr/{_W}pStyle")
        style_name = (style.get(f"{_W}val") if style is not None else "") or ""
        lowered = style_name.lower()
        if lowered.startswith("heading") or lowered in {"title", "subtitle"}:
            digits = "".join(ch for ch in style_name if ch.isdigit())
            level = int(digits) if digits else (1 if lowered == "title" else 2)
        else:
            outline = paragraph.find(f"{_W}pPr/{_W}outlineLvl")
            if outline is not None and (outline.get(f"{_W}val") or "").isdigit():
                level = int(outline.get(f"{_W}val") or "0") + 1
        blocks.append((text if level else None, level, text))

    sections: list[ExtractedSection] = []
    heading: str | None = None
    level = 0
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            sections.append(
                ExtractedSection(
                    ordinal=len(sections),
                    heading=heading,
                    level=level,
                    page_start=None,
                    page_end=None,
                    text="\n".join(buffer).strip(),
                )
            )

    for block_heading, block_level, text in blocks:
        if block_heading is not None:
            flush()
            buffer.clear()
            heading, level = block_heading, block_level
        else:
            buffer.append(text)
    flush()
    return tuple(section for section in sections if section.text)


def _pptx_sections(data: bytes) -> tuple[ExtractedSection, ...]:
    with _safe_open_zip(data) as archive:
        names = [
            name
            for name in archive.namelist()
            if name.startswith("ppt/slides/slide") and name.endswith(".xml")
        ]

        def slide_number(name: str) -> int:
            found = re.search(r"slide(\d+)\.xml", name)
            return int(found.group(1)) if found else 0

        names.sort(key=slide_number)
        sections: list[ExtractedSection] = []
        for name in names:
            root = ElementTree.fromstring(archive.read(name))
            texts = [node.text for node in root.iter(f"{_A}t") if node.text]
            joined = " ".join(texts).strip()
            if joined:
                number = slide_number(name)
                sections.append(
                    ExtractedSection(
                        ordinal=len(sections),
                        heading=f"Slide {number}",
                        level=1,
                        page_start=number,
                        page_end=number,
                        text=joined,
                    )
                )
        return tuple(sections)


def _xlsx_sections(data: bytes) -> tuple[ExtractedSection, ...]:
    """One section per sheet, with the sheet's real name where it can be read."""
    with _safe_open_zip(data) as archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.iter(f"{_S}si"):
                shared.append("".join(node.text or "" for node in item.iter(f"{_S}t")))
        # Resolve sheet display names through the workbook relationship file.
        names_by_target: dict[str, str] = {}
        try:
            workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
            rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            rel_targets = {
                rel.get("Id"): (rel.get("Target") or "").lstrip("/")
                for rel in rels
            }
            for sheet in workbook.iter(f"{_S}sheet"):
                rid = next(
                    (value for key, value in sheet.attrib.items() if key.endswith("}id")),
                    None,
                )
                target = rel_targets.get(rid or "", "")
                if target:
                    names_by_target[target.replace("xl/", "", 1)] = sheet.get("name") or ""
        except (KeyError, ElementTree.ParseError):
            names_by_target = {}
        sheets = sorted(
            name
            for name in archive.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        sections: list[ExtractedSection] = []
        for name in sheets:
            root = ElementTree.fromstring(archive.read(name))
            rows: list[str] = []
            for row in root.iter(f"{_S}row"):
                cells: list[str] = []
                for cell in row.iter(f"{_S}c"):
                    cell_type = cell.get("t")
                    value_node = cell.find(f"{_S}v")
                    inline = cell.find(f"{_S}is")
                    if inline is not None:
                        text = "".join(node.text or "" for node in inline.iter(f"{_S}t"))
                    elif value_node is None or value_node.text is None:
                        text = ""
                    elif cell_type == "s":
                        try:
                            text = shared[int(value_node.text)]
                        except (ValueError, IndexError):
                            text = ""
                    else:
                        text = value_node.text
                    cells.append(_cell_text(text))
                line = ", ".join(cell for cell in cells if cell)
                if line:
                    rows.append(line)
            if rows:
                relative = name.replace("xl/", "", 1)
                sections.append(
                    ExtractedSection(
                        ordinal=len(sections),
                        heading=names_by_target.get(relative) or f"Sheet {len(sections) + 1}",
                        level=1,
                        page_start=None,
                        page_end=None,
                        text="\n".join(rows),
                    )
                )
        return tuple(sections)


def _pdf_sections(data: bytes) -> tuple[ExtractedSection, ...]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:  # noqa: BLE001 - any failure means "cannot read"
                return ()
        sections: list[ExtractedSection] = []
        for index, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                sections.append(
                    ExtractedSection(
                        ordinal=len(sections),
                        heading=f"Page {index}",
                        level=1,
                        page_start=index,
                        page_end=index,
                        text=text,
                    )
                )
        return tuple(sections)
    except (PdfReadError, ValueError, OSError, KeyError, IndexError, TypeError):
        return ()


def _markdown_sections(data: bytes) -> tuple[ExtractedSection, ...]:
    """Split on ATX headings, ignoring ``#`` inside fenced code blocks."""
    text = data.decode("utf-8", errors="ignore")
    sections: list[ExtractedSection] = []
    heading: str | None = None
    level = 0
    buffer: list[str] = []
    in_fence = False

    def flush() -> None:
        body = "\n".join(buffer).strip()
        if body or heading:
            sections.append(
                ExtractedSection(
                    ordinal=len(sections),
                    heading=heading,
                    level=level,
                    page_start=None,
                    page_end=None,
                    text=body,
                )
            )

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
        match = None if in_fence else re.match(r"^(#{1,6})\s+(.*\S)\s*$", line)
        if match:
            flush()
            buffer.clear()
            level = len(match.group(1))
            heading = match.group(2)
        else:
            buffer.append(line)
    flush()
    return tuple(section for section in sections if section.text.strip())


def _pdf_ocr_sections(
    data: bytes, settings: Settings
) -> tuple[tuple[ExtractedSection, ...], tuple[str, ...]]:
    """OCR a PDF that carries no text layer (a scan or photo export)."""
    ocr = ocr_pdf_pages(data, settings)
    if not ocr.pages:
        return (), ((ocr.reason,) if ocr.reason else ())
    sections = tuple(
        ExtractedSection(
            ordinal=index,
            heading=f"Page {page.page_number}",
            level=1,
            page_start=page.page_number,
            page_end=page.page_number,
            text=page.text,
        )
        for index, page in enumerate(ocr.pages)
    )
    warnings = [OCR_WARNING]
    if ocr.reason:
        warnings.append(ocr.reason)
    return sections, tuple(warnings)


def _text_sections(
    kind: str, filename: str, data: bytes, settings: Settings
) -> tuple[tuple[ExtractedSection, ...], tuple[str, ...]]:
    """Sections and warnings for one non-archive file.

    Shared by ordinary documents and archive members, so a member is read by
    exactly the same parser and guards as a top-level upload.
    """
    if kind == KIND_PDF:
        sections = _pdf_sections(data)
        if sections:
            return sections, ()
        return _pdf_ocr_sections(data, settings)
    if kind == KIND_DOCX:
        return _docx_sections(data), ()
    if kind == KIND_PPTX:
        return _pptx_sections(data), ()
    if kind == KIND_XLSX:
        return _xlsx_sections(data), ()
    if kind == KIND_CSV:
        text = _read_csv(data).strip()
        return ((ExtractedSection(0, filename, 1, None, None, text),) if text else ()), ()
    if kind == KIND_MARKDOWN:
        return _markdown_sections(data), ()
    if kind == KIND_SOURCE:
        text = data.decode("utf-8", errors="ignore").strip()
        return ((ExtractedSection(0, filename, 1, None, None, text),) if text else ()), ()
    if kind == KIND_IMAGE:
        ocr = ocr_image(data, settings)
        if not ocr.text:
            return (), ((ocr.reason,) if ocr.reason else ())
        return (
            (ExtractedSection(0, filename, 1, None, None, ocr.text),),
            (OCR_WARNING,),
        )
    # KIND_TEXT and any text/* fallback.
    text = _read_plain(data).strip()
    return ((ExtractedSection(0, filename, 1, None, None, text),) if text else ()), ()


def _archive_sections(
    data: bytes, settings: Settings
) -> tuple[tuple[ExtractedSection, ...], tuple[str, ...]]:
    """Expand a ZIP in memory, reading each member through the normal parser.

    Nothing is written to disk, so a member path cannot escape the archive.
    Only each document's text is retained; filenames are kept as provenance.
    Nested archives are not expanded (a cheap recursion bomb), and a member
    over the configured limit is skipped with a warning the student can see.
    """
    limit = settings.memory_archive_max_members
    per_member = settings.memory_archive_max_member_bytes
    sections: list[ExtractedSection] = []
    warnings: list[str] = []
    with _safe_open_zip(data) as archive:
        members = []
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = PurePath(info.filename).as_posix()
            base = PurePath(name).name
            if name.startswith("__MACOSX/") or base.startswith("."):
                continue
            members.append((name, info))
        if len(members) > limit:
            warnings.append(
                f"Only the first {limit} archive members were read; "
                f"{len(members) - limit} were skipped."
            )
            members = members[:limit]

        for name, info in members:
            kind = classify_document(name, "")
            if kind == KIND_ARCHIVE:
                warnings.append(f"Skipped {name}: nested archives are not expanded.")
                continue
            if kind == KIND_UNSUPPORTED:
                warnings.append(f"Skipped {name}: no tested text extractor.")
                continue
            if info.file_size > per_member:
                warnings.append(f"Skipped {name}: larger than the per-member limit.")
                continue
            try:
                with archive.open(info) as handle:
                    raw = handle.read(per_member + 1)
            except (zipfile.BadZipFile, RuntimeError, OSError):
                warnings.append(f"Skipped {name}: the member could not be read.")
                continue
            if len(raw) > per_member:
                warnings.append(f"Skipped {name}: larger than the per-member limit.")
                continue
            if not raw:
                continue
            try:
                member_sections, member_warnings = _text_sections(kind, name, raw, settings)
            except (zipfile.BadZipFile, ElementTree.ParseError, ValueError):
                warnings.append(f"Skipped {name}: the member could not be parsed.")
                continue
            if not member_sections:
                detail = member_warnings[0] if member_warnings else "no extractable text"
                warnings.append(f"Skipped {name}: {detail}")
                continue
            warnings.extend(f"{name}: {warning}" for warning in member_warnings)
            for section in member_sections:
                sections.append(
                    ExtractedSection(
                        ordinal=len(sections),
                        heading=section.heading or name,
                        level=section.level or 1,
                        page_start=section.page_start,
                        page_end=section.page_end,
                        text=section.text,
                        source_path=name,
                    )
                )
    return tuple(sections), tuple(warnings[:20])


def extract_sections(
    filename: str, mime_type: str, data: bytes, settings: Settings | None = None
) -> ExtractionResult:
    """Parse *data* into located sections.

    Returns a reason instead of inventing content when a format cannot be read:
    an image without an OCR engine, or an archive with no readable members. A
    hostile archive raises ``ValueError`` so ingestion can record a failure
    rather than presenting a truncated document as complete.
    """
    config = settings or get_settings()
    kind = classify_document(filename, mime_type)
    if kind == KIND_ARCHIVE:
        sections, warnings = _archive_sections(data, config)
        if not sections:
            return ExtractionResult(
                kind=kind,
                sections=(),
                unsupported_reason=(
                    "The archive contained no extractable text. Nested archives, "
                    "unsupported files and images without OCR are skipped."
                ),
                warnings=warnings,
            )
        return ExtractionResult(
            kind=kind,
            sections=sections,
            warnings=warnings,
            char_count=sum(len(section.text) for section in sections),
        )
    if kind == KIND_UNSUPPORTED:
        return ExtractionResult(
            kind=kind,
            sections=(),
            unsupported_reason="This file type has no tested text extractor.",
        )

    try:
        sections, warnings = _text_sections(kind, filename, data, config)
    except (zipfile.BadZipFile, ElementTree.ParseError) as exc:
        return ExtractionResult(
            kind=kind,
            sections=(),
            unsupported_reason=f"The file could not be parsed as {kind}: {type(exc).__name__}.",
        )

    if not sections:
        reason = warnings[0] if warnings else None
        return ExtractionResult(
            kind=kind,
            sections=(),
            unsupported_reason=reason
            or (
                "No extractable text was found. A scanned or image-only file "
                "needs OCR, which this deployment does not run."
            ),
            warnings=warnings,
        )
    char_count = sum(len(section.text) for section in sections)
    return ExtractionResult(
        kind=kind,
        sections=sections,
        warnings=warnings,
        char_count=char_count,
    )
