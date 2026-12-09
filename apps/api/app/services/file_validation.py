import re
from pathlib import PurePath

from fastapi import UploadFile

from app.core.errors import AppError

OFFICE_MIME = "application/vnd.openxmlformats-officedocument"

#: Resource types the analysis and ingestion layers can read. Source-code files
#: are included because the ingestion reader classifies them; the upload
#: boundary is the place that must agree, or the feature exists only in tests.
SOURCE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".c", ".h", ".cpp", ".hpp",
    ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".sql", ".html",
    ".css", ".scss", ".json", ".yaml", ".yml", ".sh", ".toml", ".xml",
}
ALLOWED_EXTENSIONS = {
    ".pdf",
    ".txt",
    ".docx",
    ".md",
    ".csv",
    ".pptx",
    ".xlsx",
    ".zip",
    ".png",
    ".jpg",
    ".jpeg",
    *SOURCE_EXTENSIONS,
}
_SOURCE_MIME_TYPES = {
    "text/plain",
    "text/x-python",
    "application/x-python",
    "text/javascript",
    "application/javascript",
    "text/typescript",
    "application/typescript",
    "text/html",
    "text/css",
    "application/json",
    "application/xml",
    "text/xml",
    "application/yaml",
    "text/yaml",
    "application/x-yaml",
    "application/toml",
    "application/sql",
    "application/x-sh",
    "text/x-shellscript",
    "text/x-java",
    "text/x-c",
    "text/x-c++",
    "text/x-csharp",
    "text/x-go",
    "text/x-rust",
    "text/x-ruby",
    "text/x-php",
    "text/x-swift",
    "text/x-kotlin",
}
ALLOWED_MIME_TYPES = {
    ".pdf": {"application/pdf"},
    ".txt": {"text/plain"},
    ".docx": {f"{OFFICE_MIME}.wordprocessingml.document"},
    ".md": {"text/markdown", "text/plain"},
    ".csv": {"text/csv", "text/plain", "application/csv"},
    ".pptx": {f"{OFFICE_MIME}.presentationml.presentation"},
    ".xlsx": {f"{OFFICE_MIME}.spreadsheetml.sheet"},
    ".zip": {"application/zip", "application/x-zip-compressed"},
    ".png": {"image/png"},
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    **{extension: _SOURCE_MIME_TYPES for extension in SOURCE_EXTENSIONS},
}

SUPPORTED_FILE_TYPES = (
    "PDF, TXT, DOCX, MD, CSV, PPTX, XLSX, ZIP, PNG, JPG, JPEG, and source code"
)


def safe_filename(filename: str | None) -> str:
    if not filename:
        raise AppError(422, "INVALID_FILENAME", "A filename is required.")
    normalized = PurePath(filename.replace("\\", "/")).name.replace("\x00", "").strip()
    normalized = re.sub(r"[\r\n\t]", "", normalized)
    if not normalized or normalized in {".", ".."}:
        raise AppError(422, "INVALID_FILENAME", "The filename is invalid.")
    if len(normalized) > 255:
        raise AppError(422, "INVALID_FILENAME", "The filename is too long.")
    return normalized


def validate_upload(upload: UploadFile) -> tuple[str, str, str]:
    filename = safe_filename(upload.filename)
    extension = PurePath(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise AppError(
            415,
            "UNSUPPORTED_FILE_TYPE",
            f"Supported file types are {SUPPORTED_FILE_TYPES}.",
        )
    mime_type = (upload.content_type or "").lower().split(";", 1)[0].strip()
    if mime_type not in ALLOWED_MIME_TYPES[extension]:
        raise AppError(415, "UNSUPPORTED_FILE_TYPE", "The file content type is not allowed.")
    return filename, extension, mime_type
