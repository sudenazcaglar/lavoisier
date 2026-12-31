"""Bounded, deterministic preparation of user-owned catalog inputs.

No Azure request is made by this module. Originals belong in private blob
storage; prepared content is the limited analysis input, not a replacement.
"""

import csv
import hashlib
import io
import json
import warnings
import zipfile
from dataclasses import dataclass, replace
from pathlib import PurePath
from typing import Any, Literal
from uuid import UUID

from openpyxl import load_workbook
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader


MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 20
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_EDGE = 1600
MAX_IMAGE_BYTES = 1_500_000
MAX_TEXT_CHARS = 24_000
MAX_SEGMENTS = 200
MAX_ROWS = 200
MAX_COLUMNS = 32
MAX_XLSX_UNCOMPRESSED = 32 * 1024 * 1024
MAX_XLSX_ENTRIES = 300

SourceKind = Literal["photo", "pdf", "spreadsheet", "text"]


class SourceValidationError(ValueError):
    """Safe, actionable input error without document data in the message."""


@dataclass(frozen=True)
class SourceSegment:
    key: str
    text: str
    locator: dict[str, Any]


@dataclass(frozen=True)
class PreparedSource:
    source_id: UUID
    kind: SourceKind
    content_type: str
    sha256: str
    original_size: int
    segments: tuple[SourceSegment, ...] = ()
    image: bytes | None = None  # sanitized JPEG, no metadata
    pdf: bytes | None = None    # awaiting the existing document analyzer
    pdf_pages: int | None = None
    notices: tuple[str, ...] = ()


def _text_segments(segments: list[SourceSegment]) -> tuple[SourceSegment, ...]:
    if not segments:
        raise SourceValidationError("The source has no readable content.")
    if len(segments) > MAX_SEGMENTS or sum(len(s.text) for s in segments) > MAX_TEXT_CHARS:
        raise SourceValidationError("The source is too large for one extraction. Split it into smaller files.")
    return tuple(segments)


def _decode(data: bytes) -> str:
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            value = data.decode("utf-16")
        else:
            value = data.decode("utf-8-sig")
    except UnicodeError:
        raise SourceValidationError("Save the text or spreadsheet as UTF-8 and try again.") from None
    if "\x00" in value:
        raise SourceValidationError("The file is not a supported text file.")
    if len(value) > MAX_TEXT_CHARS:
        raise SourceValidationError("The source is too large for one extraction. Split it into smaller files.")
    return value


def _plain_text(data: bytes) -> tuple[SourceSegment, ...]:
    segments = [
        SourceSegment(f"line-{n}", line.strip(), {"line": n})
        for n, line in enumerate(_decode(data).splitlines(), 1) if line.strip()
    ]
    return _text_segments(segments)


def _row_segment(row: tuple[Any, ...] | list[Any], n: int, *, sheet: str | None = None) -> SourceSegment | None:
    if len(row) > MAX_COLUMNS:
        raise SourceValidationError("A spreadsheet may contain at most 32 columns per row.")
    if not any(v is not None and str(v).strip() for v in row):
        return None
    # Preserve columns, empty cells, and original values rather than guessing
    # which column is a price or header. Do not evaluate user formulas.
    text = json.dumps(list(row), ensure_ascii=False, default=str, allow_nan=False)
    return SourceSegment(f"row-{n}", text, {"row": n, **({"sheet": sheet} if sheet is not None else {})})


def _delimited(data: bytes, *, tsv: bool) -> tuple[SourceSegment, ...]:
    text = _decode(data)
    if tsv:
        delimiter = "\t"
    else:
        try:
            delimiter = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
    segments = []
    try:
        for n, row in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True), 1):
            if n > MAX_ROWS:
                raise SourceValidationError("Split the spreadsheet into files of at most 200 rows.")
            segment = _row_segment(row, n)
            if segment is not None:
                segments.append(segment)
    except csv.Error:
        raise SourceValidationError("The delimited spreadsheet is malformed.") from None
    return _text_segments(segments)


def _xlsx(data: bytes) -> tuple[tuple[SourceSegment, ...], tuple[str, ...]]:
    book = None
    try:
        # Bound expanded XML before invoking the parser, and reject active or
        # externally linked workbook content. openpyxl also uses defusedxml.
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_XLSX_ENTRIES or sum(e.file_size for e in entries) > MAX_XLSX_UNCOMPRESSED:
                raise SourceValidationError("The workbook is too large after decompression.")
            names = [e.filename.lower() for e in entries]
            if len(set(names)) != len(names) or "[content_types].xml" not in names or "xl/workbook.xml" not in names:
                raise SourceValidationError("This is not a valid XLSX workbook.")
            if any("vbaproject" in name or name.startswith(("xl/externallinks/", "xl/embeddings/")) for name in names):
                raise SourceValidationError("Workbooks with macros, external links, or embedded files are not supported.")
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        segments: list[SourceSegment] = []
        notices = ["Spreadsheet formulas are not evaluated; only stored cell values are analyzed."]
        if any(sheet.sheet_state != "visible" for sheet in book.worksheets):
            notices.append("Hidden worksheets were not included in analysis.")
        total_rows = 0
        for sheet_index, sheet in enumerate(book.worksheets, 1):
            if sheet.sheet_state != "visible":
                continue
            # Do not trust a possibly incorrect worksheet dimension declaration.
            sheet.reset_dimensions()
            for n, row in enumerate(sheet.iter_rows(values_only=True), 1):
                total_rows += 1
                if total_rows > MAX_ROWS:
                    raise SourceValidationError("Split the workbook into files of at most 200 visible rows.")
                segment = _row_segment(row, n, sheet=sheet.title)
                if segment is not None:
                    segments.append(replace(segment, key=f"sheet-{sheet_index}-row-{n}"))
        return _text_segments(segments), tuple(notices)
    except SourceValidationError:
        raise
    except Exception:
        raise SourceValidationError("The XLSX workbook could not be read.") from None
    finally:
        if book is not None:
            book.close()


def _photo(data: bytes, extension: str) -> bytes:
    expected = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[extension]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format != expected or getattr(image, "n_frames", 1) != 1:
                    raise SourceValidationError("Upload a single photo in its actual JPEG, PNG, or WebP format.")
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise SourceValidationError("The photo is too large. Resize it before uploading.")
                image = ImageOps.exif_transpose(image)
                image.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE), Image.Resampling.LANCZOS)
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                # Re-encoding removes EXIF/location metadata and sends the
                # model only a bounded photo, not arbitrary supplied bytes.
                for quality in (88, 75, 60):
                    output = io.BytesIO()
                    background.save(output, "JPEG", quality=quality, optimize=True)
                    normalized = output.getvalue()
                    if len(normalized) <= MAX_IMAGE_BYTES:
                        return normalized
                raise SourceValidationError("The photo could not be reduced to the analysis size limit.")
    except SourceValidationError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise SourceValidationError("The photo could not be decoded safely.") from None


def _pdf_page_count(data: bytes) -> int:
    if not data.startswith(b"%PDF-"):
        raise SourceValidationError("The file is not a PDF.")
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise SourceValidationError("Password-protected PDFs are not supported.")
        count = len(reader.pages)
        if not 1 <= count <= MAX_PDF_PAGES:
            raise SourceValidationError("Split the PDF into files of at most 20 pages.")
        return count
    except SourceValidationError:
        raise
    except Exception:
        raise SourceValidationError("The PDF is malformed or could not be read.") from None


def prepare_source(source_id: UUID, original_name: str, data: bytes) -> PreparedSource:
    """Validate a complete source before any upload or billable model request."""
    if not isinstance(source_id, UUID):
        raise SourceValidationError("A valid source identifier is required.")
    if not isinstance(original_name, str) or not 1 <= len(original_name) <= 255 or any(c in original_name for c in ("/", "\\", "\x00")):
        raise SourceValidationError("A valid file name is required.")
    if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_FILE_BYTES:
        raise SourceValidationError("Upload a nonempty file of at most 10 MiB.")
    extension = PurePath(original_name).suffix.lower()
    common = {"source_id": source_id, "sha256": hashlib.sha256(data).hexdigest(), "original_size": len(data)}
    if extension in (".jpg", ".jpeg", ".png", ".webp"):
        mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}[extension]
        return PreparedSource(**common, kind="photo", content_type=mime, image=_photo(data, extension))
    if extension == ".pdf":
        return PreparedSource(**common, kind="pdf", content_type="application/pdf", pdf=data, pdf_pages=_pdf_page_count(data))
    if extension == ".txt":
        return PreparedSource(**common, kind="text", content_type="text/plain", segments=_plain_text(data))
    if extension in (".csv", ".tsv"):
        return PreparedSource(**common, kind="spreadsheet", content_type="text/tab-separated-values" if extension == ".tsv" else "text/csv",
                              segments=_delimited(data, tsv=extension == ".tsv"))
    if extension == ".xlsx":
        segments, notices = _xlsx(data)
        return PreparedSource(**common, kind="spreadsheet", content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                              segments=segments, notices=notices)
    raise SourceValidationError("Supported files: JPEG, PNG, WebP, PDF, XLSX, CSV, TSV, and TXT. Convert HEIC photos first.")


def attach_pdf_layout(source: PreparedSource, contents: tuple[dict[str, Any], ...]) -> PreparedSource:
    """Attach the result of the existing Content Understanding operation.

    Retain actual analyzer page ranges. Never invent individual page numbers
    when the service returned combined multi-page Markdown.
    """
    if source.kind != "pdf" or source.pdf is None or source.pdf_pages is None:
        raise SourceValidationError("Expected a validated PDF awaiting layout extraction.")
    segments = []
    for n, content in enumerate(contents, 1):
        if not isinstance(content, dict) or content.get("kind") != "document":
            raise SourceValidationError("The document layout response was invalid.")
        first, last, text = content.get("startPageNumber"), content.get("endPageNumber"), content.get("markdown")
        if (type(first) is not int or type(last) is not int or not 1 <= first <= last <= source.pdf_pages
                or not isinstance(text, str)):
            raise SourceValidationError("The document layout is missing a valid source page range.")
        if text.strip():
            segments.append(SourceSegment(f"layout-{n}", text.strip(), {"start_page": first, "end_page": last}))
    return replace(source, pdf=None, segments=_text_segments(segments))
