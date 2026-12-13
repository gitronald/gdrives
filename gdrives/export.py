"""Export a Google Doc, Sheet, or Slides to Office/text formats via the Drive API.

``files.export`` caps the exported content at 10 MB. A file past the cap is
fetched through its ``exportLinks`` entry instead, which has no such cap (see
:func:`export_file`).
"""

import json
import re
import sys
from pathlib import Path

from googleapiclient.errors import HttpError

from gdrives.files import Service, extract_drive_id
from gdrives.local import atomic_output, line_ending
from gdrives.retry import with_retry

_OOXML = "application/vnd.openxmlformats-officedocument"

# Single source of truth for Google-native exports: type label -> (extension, MIME).
# download.py derives its label->extension map from this; EXPORT_MIME_TYPES derives
# the extension->MIME map below. Add a new exportable native type here only.
NATIVE_EXPORTS = {
    "gdoc": (".docx", f"{_OOXML}.wordprocessingml.document"),
    "gsheet": (".xlsx", f"{_OOXML}.spreadsheetml.sheet"),
    "gslides": (".pptx", f"{_OOXML}.presentationml.presentation"),
}

# Extension -> export MIME type. Derived from NATIVE_EXPORTS, plus the type-specific
# text formats: CSV (Sheets only) and plain text / Markdown (Docs only). These are
# reachable via an explicit `-o file.<ext>`, never via folder auto-export.
EXPORT_MIME_TYPES = {ext: mime for ext, mime in NATIVE_EXPORTS.values()}
EXPORT_MIME_TYPES[".csv"] = "text/csv"
EXPORT_MIME_TYPES[".txt"] = "text/plain"
EXPORT_MIME_TYPES[".md"] = "text/markdown"


# The exports that are text, whose line endings --newline can rewrite.
TEXT_EXTENSIONS = frozenset({".csv", ".txt", ".md"})

# A CSV row ending outside a quoted cell. A quote opens a cell only at the start
# of one (the file's start, or after a comma or a line ending), the same rule the
# csv module reads by, and a doubled quote inside a cell is part of it; a cell
# left open at the end of the file runs to it. A line ending is CRLF, LF, or a
# lone CR, as the csv module reads them, so a conversion never merges a CR with
# the LF after it. A byte-order mark is no part of the first cell, so the scan
# starts after one.
_CSV_SCAN = re.compile(
    rb'(?P<cell>(?<![^,\r\n])"[^"]*(?:""[^"]*)*(?:"|\Z))|(?P<end>\r\n|\r|\n)'
)
_TEXT_END = re.compile(rb"\r\n|\r|\n")
_BOM = b"\xef\xbb\xbf"


def mime_for_output(output_path: str) -> str:
    """Return the export MIME type for the given output path's extension."""
    suffix = Path(output_path).suffix.lower()
    try:
        return EXPORT_MIME_TYPES[suffix]
    except KeyError:
        supported = ", ".join(sorted(EXPORT_MIME_TYPES))
        raise ValueError(
            f"Unsupported output extension {suffix!r}. Supported: {supported}"
        )


def set_line_endings(
    content: bytes, extension: str, newline: str, cells: bool = False
) -> bytes:
    """Rewrite the line endings of a text export to ``newline`` (``lf`` or ``crlf``).

    Works on the bytes Drive sent, so a file that is not valid UTF-8 is not
    corrupted or refused. A line ending is ``\\r\\n``, ``\\n``, or a lone ``\\r``,
    as Python's universal newlines read them (Drive sends no lone ``\\r``).
    In a ``.txt`` or ``.md`` file every line ending is rewritten. In a ``.csv``
    file a line break inside a quoted cell is part of the cell's value and
    stays as the cell holds it: only the row endings change, and which cells
    are quoted, and every other byte, stay as they were. A UTF-8 byte-order
    mark at the start of the file is kept, and the first cell starts after it.

    ``cells`` rewrites the line breaks inside the quoted cells of a ``.csv``
    file as well, so the file holds one line ending throughout. That changes
    the values of those cells, which is why it is asked for and not the
    default. It changes nothing for a ``.txt`` or ``.md`` file.
    """
    ending = line_ending(newline).encode()
    if cells or extension.lower() != ".csv":
        return _TEXT_END.sub(ending, content)

    def row_ending(match: re.Match[bytes]) -> bytes:
        return ending if match.group("end") else match.group("cell")

    mark = _BOM if content.startswith(_BOM) else b""
    return mark + _CSV_SCAN.sub(row_ending, content[len(mark) :])


def check_newline(output_path: str, newline: str | None, cells: bool = False) -> None:
    """Refuse a ``newline`` that is not one, or that goes with a binary export.

    ``cells`` is refused without a ``newline`` to rewrite them to, and for
    any export but a ``.csv`` file, the one that has cells.
    """
    suffix = Path(output_path).suffix.lower()
    if cells and newline is None:
        raise ValueError("newline_cells needs a newline to rewrite the cells to")
    if newline is None:
        return
    line_ending(newline)
    if suffix not in TEXT_EXTENSIONS:
        raise ValueError(
            f"newline applies to a text export ({', '.join(sorted(TEXT_EXTENSIONS))}), "
            f"not {suffix!r}"
        )
    if cells and suffix != ".csv":
        raise ValueError(f"newline_cells applies to a .csv export, not {suffix!r}")


# The reason Drive gives when the exported content would pass files.export's cap.
EXPORT_SIZE_REASON = "exportSizeLimitExceeded"


def fetch_export_link(service: Service, link: str) -> bytes:
    """GET an export link, checking the status: a 429 or 401 body is HTML, never bytes.

    An export link is an entry of a file's (or a revision's) ``exportLinks``,
    fetched with the service's own credentials. Retried on 429 and 5xx, since
    export links are rate limited separately from the rest of the API and have
    been seen to answer a burst of fetches with a 429. Any other non-200 status
    raises a clear `HttpError` naming it, and its (HTML) body is never returned.
    """

    def attempt() -> bytes:
        response, content = service._http.request(link, "GET")
        if response.status != 200:
            raise HttpError(response, content, uri=link)
        return content

    return with_retry(attempt)


def _error_reasons(error: HttpError) -> set[str]:
    """The ``reason`` of each entry in an API error body, or none if it has none.

    Drive's older error shape lists them under ``error.errors``, and the newer
    one under ``error.details``. Both are read; a malformed body has none.
    """
    try:
        body = json.loads(error.content)
        failure = body["error"]
    except (ValueError, TypeError, KeyError):
        return set()
    if not isinstance(failure, dict):
        return set()
    reasons: set[str] = set()
    for key in ("errors", "details"):
        entries = failure.get(key)
        if isinstance(entries, list):
            reasons.update(
                item["reason"]
                for item in entries
                if isinstance(item, dict) and isinstance(item.get("reason"), str)
            )
    return reasons


def _export_link(service: Service, file_id: str, mime: str) -> str | None:
    """The file's export link for ``mime``, or None when it offers none."""
    request = service.files().get(
        fileId=file_id, fields="exportLinks", supportsAllDrives=True
    )
    links = with_retry(request.execute).get("exportLinks") or {}
    link = links.get(mime)
    return link if isinstance(link, str) and link else None


def export_file(
    service: Service,
    file_id: str,
    output_path: str,
    newline: str | None = None,
    newline_cells: bool = False,
):
    """Export a Doc, Sheet, or Slides to the format implied by output_path.

    ``newline`` (``"lf"`` or ``"crlf"``) rewrites the line endings of a text
    export (``.csv``, ``.txt``, ``.md``) before the file appears under its name;
    None leaves the bytes as Drive sent them. It is refused, before any request,
    for a binary format and for any other value. ``newline_cells`` rewrites the
    line breaks inside the quoted cells of a ``.csv`` export too
    (:func:`set_line_endings`), and is refused without ``newline`` and for any
    other format.

    ``files.export`` is the first attempt: one request that returns the whole
    content, retried on a 429, a 5xx, or a transport failure
    (:func:`gdrives.retry.with_retry`). When Drive refuses it because the
    exported content would pass its 10 MB cap (403 ``exportSizeLimitExceeded``),
    the file's ``exportLinks`` entry for the same MIME type is fetched instead,
    after a line on stderr saying so, and the export goes on as usual. Any
    other error is raised as it came, and so is the size refusal when the file
    offers no link for that type.
    """
    mime = mime_for_output(output_path)
    check_newline(output_path, newline, newline_cells)
    request = service.files().export(fileId=file_id, mimeType=mime)
    try:
        content = with_retry(request.execute)
    except HttpError as e:
        if EXPORT_SIZE_REASON not in _error_reasons(e):
            raise
        link = _export_link(service, file_id, mime)
        if link is None:
            raise e from None
        print(
            "Too large for files.export (over 10 MB); downloading through the "
            f"file's export link instead: {output_path}",
            file=sys.stderr,
        )
        content = fetch_export_link(service, link)
    if newline is not None:
        content = set_line_endings(
            content, Path(output_path).suffix, newline, cells=newline_cells
        )
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(out) as f:
        f.write(content)
    print(f"Exported to {output_path} ({len(content)} bytes)")


def run(
    source: str,
    output: str,
    newline: str | None = None,
    newline_cells: bool = False,
):
    """Export a Doc (.docx/.txt/.md), Sheet (.xlsx/.csv), or Slides (.pptx) file."""
    from gdrives.auth import build_drive_service

    check_newline(output, newline, newline_cells)
    file_id = extract_drive_id(source)
    print(f"File ID: {file_id}", file=sys.stderr)

    service = build_drive_service()
    export_file(service, file_id, output, newline=newline, newline_cells=newline_cells)
