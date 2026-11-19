"""Convert one document to Markdown meant as context for AI models.

Design rules:
- Nothing visible in the original may silently disappear. Every PDF page is
  checked against its raw text layer; image text is recognised by OCR.
- Human and AI must be able to point at the same place: PDF pages and slides
  carry visible markers with the page number shown by PDF viewers (plus the
  printed page label when it differs), spreadsheets keep Excel cell addresses.
- Layout only matters where it carries meaning (headings, lists, tables).
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from datetime import date, datetime, time
from pathlib import Path

import ocr

IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".heic", ".bmp"}
SHEETS = {".xlsx", ".xlsm", ".xls", ".csv"}
SUPPORTED = {".pdf", ".docx", ".pptx", ".html", ".htm"} | SHEETS | IMAGES

# Images smaller than this share of the page (logos, icons) are not worth OCR.
MIN_IMAGE_SHARE = 0.03
# Pages with less text than this and a large image are scans and recognised as a whole.
SCAN_TEXT_LIMIT = 50
# Share of the raw text-layer words that must survive layout analysis, otherwise the raw text is used.
MIN_RECALL = 0.9
# Spreadsheets: beyond this, tables stop being useful context and are cut (with a note).
MAX_SHEET_ROWS = 3000
MAX_FORMULAS = 400


class ConversionError(Exception):
    """Expected problem with a source file; the message is shown to the user."""


# --- shared helpers -------------------------------------------------------------

def _words(text: str) -> set[str]:
    return set(re.findall(r"\w{2,}", unicodedata.normalize("NFKC", text).casefold()))


def _garbled(text: str) -> bool:
    """Broken font encodings yield private-use or replacement characters instead of letters."""
    letters = [c for c in text if not c.isspace()]
    if len(letters) < 20:
        return False
    bad = sum(1 for c in letters if c == "\ufffd" or unicodedata.category(c) in ("Co", "Cn", "Cc"))
    return bad / len(letters) > 0.3


def _new_ocr_lines(recognised: str, known: set[str]) -> str:
    """Drop OCR lines that only repeat text already present (e.g. text drawn over a background image)."""
    kept = []
    for line in recognised.splitlines():
        words = _words(line)
        if words and len(words & known) / len(words) >= 0.8:
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _clean(text: str) -> str:
    """Remove download-portal watermarks that carry no course content."""
    text = re.sub(r"^\s*lOMoARcPSD\|\d+\s*$", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _figure(text: str, title: str = "Abbildung") -> str:
    body = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
    return f"> [{title} – Text per OCR]\n{body}\n"


# --- figures as image files -------------------------------------------------------

# Vector drawings (charts, diagrams) smaller than this share of the page are decoration.
MIN_VECTOR_SHARE = 0.04
# A drawing cluster covering more than this is a page background or frame, not a figure.
MAX_VECTOR_SHARE = 0.8
MIN_VECTOR_PATHS = 6
# Long side of a stored figure in pixels: enough to read axis labels, small enough for many slides.
MAX_FIGURE_PIXELS = 1400


def _position(x: float, y: float, share: float) -> str:
    """Where a figure sits: centre (x, y) as fractions of page width/height, share of the page area."""
    if share > 0.7:
        return "fast die ganze Seite"
    row = "oben" if y < 1 / 3 else "unten" if y > 2 / 3 else ""
    column = "links" if x < 1 / 3 else "rechts" if x > 2 / 3 else ""
    place = " ".join(filter(None, (row, column))) or "Mitte"
    return f"{place}, ca. {max(1, round(share * 100))} % der Fläche"


class Figures:
    """Collects the pictures of one document. They are stored as files next to the Markdown file,
    so an AI model can open and look at them; the marker in the text says where each one is."""

    def __init__(self, folder: Path):
        self.folder = folder  # relative to the Markdown root, e.g. "Kurs/Vorlesung/X.abbildungen"
        self.files: dict[str, bytes] = {}

    def add_pixmap(self, stem: str, pix) -> str:
        import pymupdf

        if pix.colorspace is None or pix.colorspace.n > 3:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        longest = max(pix.width, pix.height)
        if longest > MAX_FIGURE_PIXELS:
            factor = MAX_FIGURE_PIXELS / longest
            pix = pymupdf.Pixmap(pix, max(1, round(pix.width * factor)), max(1, round(pix.height * factor)))
        data, suffix = pix.tobytes("png"), "png"
        if not pix.alpha:
            # Photos are far smaller as JPEG, diagrams with flat colours as PNG.
            jpeg = pix.tobytes("jpg", jpg_quality=80)
            if len(jpeg) * 1.5 < len(data):
                data, suffix = jpeg, "jpg"
        name = f"{stem}.{suffix}"
        self.files[name] = data
        return name

    def add_blob(self, stem: str, blob: bytes) -> str | None:
        import pymupdf

        try:
            return self.add_pixmap(stem, pymupdf.Pixmap(blob))
        except Exception:  # unknown or broken image format
            return None

    def marker(self, title: str, where: str, name: str, text: str = "") -> str:
        from urllib.parse import quote

        path = (self.folder / name).as_posix()
        lines = [f"> [{title} – {where} · Bild ansehen: `{path}`]",
                 f"> ![{title}]({quote(self.folder.name)}/{quote(name)})"]
        if text:
            lines.append("> Text in der Abbildung (per OCR):")
            lines += [f"> {line}" if line else ">" for line in text.splitlines()]
        return "\n".join(lines) + "\n"


# --- PDF ------------------------------------------------------------------------

# The layout model needs ~0.1 s for a normal slide but can take 40 s on poster-sized pages
# with thousands of vector paths and large images. Such documents are analysed in a child
# process with a time budget; pages it does not finish fall back to the raw text layer.
LAYOUT_SECONDS_PER_PAGE = 4.0
HEAVY_BYTES_PER_PAGE = 400_000
A4_AREA = 595 * 842


def _layout_batches(path: str, page_count: int, queue) -> None:
    """Child process: send {page: markdown} per batch; small batches keep losses small on timeout."""
    import pymupdf
    import pymupdf4llm

    doc = pymupdf.open(path)
    for start in range(0, page_count, 3):
        pages = list(range(start, min(start + 3, page_count)))
        chunks = pymupdf4llm.to_markdown(doc, pages=pages, page_chunks=True, show_progress=False, use_ocr=False)
        queue.put({c["metadata"]["page_number"]: c["text"].strip() for c in chunks})
    queue.put(None)


def _heavy(doc, source: Path) -> bool:
    return (source.stat().st_size / doc.page_count > HEAVY_BYTES_PER_PAGE
            or max(p.rect.width * p.rect.height for p in doc) > 2.1 * A4_AREA)


def _vector_figures(doc) -> dict[int, list]:
    """Rectangles of drawn (vector) figures per page number: charts, diagrams, flow charts.

    Text boxes, rules and table grids are left out as far as they can be told apart;
    shapes repeated on most pages belong to the slide template.
    """
    import pymupdf

    found: dict[int, list] = {}
    usage: dict[tuple, int] = {}
    for page in doc:
        try:
            drawings = page.get_drawings()
            if not MIN_VECTOR_PATHS <= len(drawings) <= 5000:
                continue
            clusters = page.cluster_drawings(drawings=drawings)
        except Exception:  # best effort: a figure less is better than a failed document
            continue
        area = page.rect.width * page.rect.height
        rects = []
        for cluster in clusters:
            rect = pymupdf.Rect(cluster) & page.rect
            if rect.is_empty or not MIN_VECTOR_SHARE <= rect.get_area() / area <= MAX_VECTOR_SHARE:
                continue
            inside = [d for d in drawings if rect.contains(d["rect"])]
            # Only straight axis-parallel strokes and boxes: a table grid or a framed text box.
            curved = sum(1 for d in inside for item in d["items"]
                         if item[0] in ("c", "qu") or (item[0] == "l" and item[1].x != item[2].x and item[1].y != item[2].y))
            words = len(page.get_text("words", clip=rect))
            if len(inside) < MIN_VECTOR_PATHS or (not curved and words > 3 * len(inside)):
                continue
            rects.append(rect)
            key = tuple(round(v) for v in rect)
            usage[key] = usage.get(key, 0) + 1
        if rects:
            found[page.number + 1] = rects
    if doc.page_count >= 4:
        for number, rects in found.items():
            found[number] = [r for r in rects if usage[tuple(round(v) for v in r)] <= doc.page_count / 2]
    return found


def _layout_pages(doc, source: Path) -> tuple[dict[int, str], int]:
    """Markdown per page from pymupdf4llm's layout analysis.

    Returns {page number: markdown} and the number of leading pages analysed.
    """
    try:
        import pymupdf4llm
    except ImportError:
        return {}, 0
    if not _heavy(doc, source):
        try:
            # use_ocr=False: our own OCR (macOS Vision) handles images and scans.
            chunks = pymupdf4llm.to_markdown(doc, page_chunks=True, show_progress=False, use_ocr=False)
        except Exception:  # best effort; the raw text layer is the safety net
            return {}, 0
        return {c["metadata"]["page_number"]: c["text"].strip() for c in chunks}, doc.page_count

    import multiprocessing
    import queue as queues

    context = multiprocessing.get_context("spawn")
    channel = context.Queue()
    child = context.Process(target=_layout_batches, args=(str(source), doc.page_count, channel), daemon=True)
    child.start()
    layout: dict[int, str] = {}
    try:
        # The first batch also pays for starting Python and loading the layout model.
        timeout = 20 + 3 * LAYOUT_SECONDS_PER_PAGE
        while True:
            batch = channel.get(timeout=timeout)
            if batch is None:
                break
            layout.update(batch)
            timeout = 3 * LAYOUT_SECONDS_PER_PAGE
    except queues.Empty:
        pass
    finally:
        if child.is_alive():
            child.kill()
        child.join(1)
    done = 0
    while done + 1 in layout:
        done += 1
    return layout, done


def pdf(source: Path, figures_out: Figures) -> tuple[str, dict]:
    import pymupdf

    try:
        doc = pymupdf.open(source)
    except pymupdf.EmptyFileError as exc:
        raise ConversionError("Datei ist leer (0 Byte)") from exc
    except (pymupdf.FileDataError, RuntimeError) as exc:
        raise ConversionError("PDF ist beschädigt oder keine PDF-Datei") from exc
    if doc.needs_pass:
        raise ConversionError("PDF ist passwortgeschützt und ohne Passwort nicht lesbar")
    if doc.page_count == 0:
        raise ConversionError("PDF enthält keine Seiten")

    layout, layout_until = _layout_pages(doc, source)

    usage: dict[int, int] = {}
    for page in doc:
        for xref in {info[0] for info in page.get_images()}:
            usage[xref] = usage.get(xref, 0) + 1
    # Images on most pages are logos or slide templates.
    decoration = {x for x, n in usage.items() if doc.page_count >= 4 and n > doc.page_count / 2}
    cache: dict[int, tuple[str, str]] = {}  # xref -> (OCR text, stored file name)
    vector = {} if _heavy(doc, source) else _vector_figures(doc)
    stats = {"seiten": doc.page_count, "ocr_seiten": [], "rohtext_seiten": [], "ohne_text": []}
    if layout_until < doc.page_count:
        stats["layout_bis"] = layout_until
    parts = []
    for index, page in enumerate(doc):
        number = index + 1
        label = page.get_label()
        marker = f"[Seite {number} von {doc.page_count}"
        if label and label != str(number):
            marker += f" · im Dokument: {label}"
        marker += "]"

        # Content-stream order: unlike sort=True it keeps overprinted "fake bold" text intact.
        raw = _clean(page.get_text("text"))
        text = _clean(layout.get(number, ""))
        raw_words = _words(raw)
        lost = raw_words and len(raw_words & _words(text)) / len(raw_words) < MIN_RECALL
        # Rotated text sometimes comes back as one word per line.
        shredded = text.count("\n") > 3 * (raw.count("\n") + 1) + 5
        if lost or shredded:
            text = raw
            stats["rohtext_seiten"].append(number)
        area = page.rect.width * page.rect.height
        images, places = [], set()
        for info in page.get_image_info(xrefs=True):
            rect = pymupdf.Rect(info["bbox"])
            place = tuple(round(v) for v in rect)
            # The same picture is often listed twice (with and without xref).
            if rect.get_area() >= MIN_IMAGE_SHARE * area and place not in places:
                places.add(place)
                images.append(info)

        sparse = len(raw) < SCAN_TEXT_LIMIT
        # No usable text layer but something is drawn: a scan, or text converted to outlines.
        if (sparse and (images or len(page.get_drawings()) > 20)) or _garbled(raw):
            recognised = ocr.recognize(page.get_pixmap(dpi=200).tobytes("png"))
            if recognised:
                stats["ocr_seiten"].append(number)
                note = "Textebene unlesbar" if not sparse else "Seite ohne Textebene"
                extra = _new_ocr_lines(raw, _words(recognised)) if not _garbled(raw) else ""
                parts.append(f"{marker}\n\n[{note} – gesamter Text per OCR]\n\n{recognised}\n"
                             + (f"\n{extra}\n" if extra else ""))
                continue

        known = _words(text)
        # Pictures (with xref) and drawn figures (xref None), top to bottom as a reader meets them.
        candidates = []
        for info in images:
            rect = pymupdf.Rect(info["bbox"]) & page.rect
            if info.get("xref", 0) not in decoration and not rect.is_empty:
                candidates.append((rect, info.get("xref", 0)))
        for rect in vector.get(number, []):
            # A frame or caption line around a picture is not a figure of its own.
            if not any((rect & other).get_area() > 0.5 * min(rect.get_area(), other.get_area())
                       for other, _ in candidates):
                candidates.append((rect, None))
        candidates.sort(key=lambda item: (round(item[0].y0), round(item[0].x0)))
        figures = []
        for rect, xref in candidates:
            if xref and xref in cache:
                recognised, name = cache[xref]
            else:
                # Render the area (applies masks/rotation) at a resolution Vision reads well.
                scale = min(4.0, max(2.0, 1200 / max(rect.width, rect.height)))
                pixmap = page.get_pixmap(clip=rect, matrix=pymupdf.Matrix(scale, scale))
                # Text in drawn figures is part of the text layer already.
                recognised = ocr.recognize(pixmap.tobytes("png")) if xref is not None else ""
                name = figures_out.add_pixmap(f"S{number:03d}-{len(figures) + 1}", pixmap)
                if xref:
                    cache[xref] = (recognised, name)
            fresh = _new_ocr_lines(recognised, known)
            fresh = fresh if len(fresh) >= 4 else ""
            where = _position((rect.x0 + rect.x1) / 2 / page.rect.width, (rect.y0 + rect.y1) / 2 / page.rect.height,
                              rect.get_area() / area)
            figures.append(figures_out.marker(f"Abbildung {len(figures) + 1} auf Seite {number}", where, name, fresh))
            known |= _words(fresh)
        if not text and not figures:
            stats["ohne_text"].append(number)
        parts.append(f"{marker}\n\n{text}\n" + "".join(f"\n{f}" for f in figures))
    return "\n".join(parts), stats


# --- Word / PowerPoint / HTML (markitdown) + OCR for embedded pictures -----------

def _markitdown(source: Path) -> str:
    from markitdown import MarkItDown

    try:
        return MarkItDown(enable_plugins=False).convert(str(source)).text_content.strip()
    except Exception as exc:
        if source.stat().st_size == 0:
            raise ConversionError("Datei ist leer (0 Byte)") from exc
        if "zip" in str(exc).lower():
            raise ConversionError("Datei ist beschädigt oder kein gültiges Office-Dokument") from exc
        raise


def _office_images(source: Path) -> dict[int, list[tuple[bytes | None, str]]]:
    """Embedded pictures per slide (pptx) or in document order under key 0 (docx).

    Each entry is (image data, position on the slide). Data is None for formats that cannot be
    read (WMF, EMF, SVG); the position is "" where it is unknown (docx) and "klein" for
    pictures too small to be a figure (logos, icons).
    """
    import posixpath
    import zipfile
    from xml.etree import ElementTree

    found: dict[int, list[tuple[bytes | None, str]]] = {}
    if source.suffix.lower() == ".pptx":
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE

        def pictures(shapes, frame=None):
            for shape in shapes:
                # Shapes inside a group use the group's own coordinates: take the group's place.
                place = frame or shape
                if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                    yield from pictures(shape.shapes, place)
                elif hasattr(shape, "image"):
                    try:
                        yield shape.image.blob, shape.image.ext, place
                    except (AttributeError, ValueError, KeyError):
                        pass

        presentation = Presentation(str(source))
        width, height = presentation.slide_width or 1, presentation.slide_height or 1
        for number, slide in enumerate(presentation.slides, 1):
            found[number] = []
            for blob, ext, place in pictures(slide.shapes):
                try:
                    share = place.width * place.height / (width * height)
                    where = _position((place.left + place.width / 2) / width, (place.top + place.height / 2) / height, share)
                    where = "klein" if share < MIN_IMAGE_SHARE else where.replace("der Fläche", "der Folie")
                except TypeError:  # placeholder without own position
                    where = ""
                found[number].append((None if ext.lower() in ("wmf", "emf", "svg") else blob, where))
        return found

    rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    with zipfile.ZipFile(source) as archive:
        targets = {rel.get("Id"): rel.get("Target")
                   for rel in ElementTree.fromstring(archive.read("word/_rels/document.xml.rels"))}
        document = ElementTree.fromstring(archive.read("word/document.xml"))
        blobs: dict[str, bytes | None] = {}
        # Every use in document order (no de-duplication), so the n-th entry is the n-th picture in the text.
        for blip in document.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}blip"):
            target = targets.get(blip.get(f"{rel_ns}embed") or "")
            if not target:
                continue
            if target not in blobs:
                name = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join("word", target))
                try:
                    blobs[target] = None if target.lower().endswith((".wmf", ".emf", ".svg")) else archive.read(name)
                except KeyError:
                    blobs[target] = None
            found.setdefault(0, []).append((blobs[target], ""))
    return found


PLACEHOLDER = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def office(source: Path, figures_out: Figures) -> tuple[str, dict]:
    body = _markitdown(source)
    pictures = _office_images(source)
    # Picture placeholders ("![Grafik 4](Grafik4.jpg)", truncated data URIs) carry no content themselves.
    known = _words(PLACEHOLDER.sub("", body))

    def figure(title: str, stem: str, blob: bytes | None, where: str) -> str:
        nonlocal known
        name = figures_out.add_blob(stem, blob) if blob else None
        text = _new_ocr_lines(ocr.recognize(blob), known) if blob else ""
        text = text if len(text) >= 4 else ""
        known |= _words(text)
        if name:
            return figures_out.marker(title, where, name, text)
        note = f"> [{title} – {where} · Bildformat nicht lesbar, bitte im Original ansehen]\n"
        return note + (_figure(text, title) if text else "")

    stats: dict = {}
    if source.suffix.lower() == ".pptx":
        pieces = re.split(r"<!-- Slide number: (\d+) -->", body)
        total = (len(pieces) - 1) // 2
        stats["folien"] = total
        out = [PLACEHOLDER.sub("", pieces[0]).strip()]
        for i in range(1, len(pieces), 2):
            number = int(pieces[i])
            text = re.sub(r"\n{3,}", "\n\n", PLACEHOLDER.sub("", pieces[i + 1])).strip()
            out.append(f"[Folie {number} von {total}]\n\n{text}\n")
            count = 0
            for blob, where in pictures.get(number, []):
                if where == "klein":  # logo or icon: no picture file, but its text must not get lost
                    small = _new_ocr_lines(ocr.recognize(blob), known) if blob else ""
                    if len(small) >= 4:
                        known |= _words(small)
                        out.append(_figure(small, "Kleine Grafik"))
                    continue
                count += 1
                out.append(figure(f"Abbildung {count} auf Folie {number}", f"F{number:03d}-{count}", blob,
                                  where or "Position siehe Folie"))
        body = "\n".join(p for p in out if p)
    else:
        entries = pictures.get(0, [])
        total = len(entries)
        # A picture inside a table cell cannot carry a multi-line marker: list those at the end instead.
        in_table = any(line.lstrip().startswith("|") and PLACEHOLDER.search(line) for line in body.splitlines())
        if total and total == len(PLACEHOLDER.findall(body)) and not in_table:
            queue = iter(enumerate(entries, 1))

            def inline(_match) -> str:
                n, (blob, _) = next(queue)
                return "\n\n" + figure(f"Abbildung {n} von {total}", f"A{n:03d}", blob, "an dieser Stelle im Text") + "\n"

            body = re.sub(r"\n{3,}", "\n\n", PLACEHOLDER.sub(inline, body))
        else:
            body = PLACEHOLDER.sub("[Abbildung]", body)
            if entries:
                body += "\n\n## Abbildungen (in der Reihenfolge des Dokuments)\n\n" + "\n".join(
                    figure(f"Abbildung {n} von {total}", f"A{n:03d}", blob, f"{n}. Bild im Dokument")
                    for n, (blob, _) in enumerate(entries, 1))
    return body + "\n", stats


def html(source: Path) -> tuple[str, dict]:
    return _markitdown(source) + "\n", {}


# --- Spreadsheets -------------------------------------------------------------------

def _column(index: int) -> str:
    name = ""
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "WAHR" if value else "FALSCH"
    if isinstance(value, float):
        value = f"{value:.10g}"
    elif isinstance(value, (datetime, date, time)):
        value = value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    return str(value).replace("|", "\\|").replace("\r", "").replace("\n", " ⏎ ").strip()


def _sheet_table(rows: list[tuple[int, list]], first_col: int) -> str:
    """Markdown table whose header holds Excel column letters and whose first column holds row numbers."""
    width = max(len(values) for _, values in rows)
    header = "| Zeile | " + " | ".join(_column(first_col + i) for i in range(width)) + " |"
    lines = [header, "|" + " --- |" * (width + 1)]
    for number, values in rows:
        cells = [_cell(v) for v in values] + [""] * (width - len(values))
        lines.append(f"| {number} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _trim(grid: dict[tuple[int, int], object]) -> tuple[list[tuple[int, list]], int, int]:
    """Rows of the used range (non-empty rows only); returns rows, first column, dropped rows."""
    if not grid:
        return [], 1, 0
    cols = [c for _, c in grid]
    first, last = min(cols), max(cols)
    rows: dict[int, list] = {}
    for (r, c), value in grid.items():
        rows.setdefault(r, [None] * (last - first + 1))[c - first] = value
    ordered = sorted(rows.items())
    dropped = max(0, len(ordered) - MAX_SHEET_ROWS)
    return ordered[:MAX_SHEET_ROWS], first, dropped


def _sheet_markdown(name: str, hidden: bool, grid: dict, formulas: list[tuple[str, str]]) -> str:
    title = f"## Tabellenblatt „{name}“" + (" (ausgeblendet)" if hidden else "")
    rows, first, dropped = _trim(grid)
    if not rows:
        return f"{title}\n\n(leeres Blatt)\n"
    parts = [title, "", _sheet_table(rows, first)]
    if dropped:
        parts.append(f"\n[… {dropped} weitere Zeilen gekürzt – vollständige Daten im Original]")
    if formulas:
        parts += ["", "Formeln (Zelle: Formel):", ""]
        parts += [f"- {ref}: `{formula}`" for ref, formula in formulas[:MAX_FORMULAS]]
        if len(formulas) > MAX_FORMULAS:
            parts.append(f"- … {len(formulas) - MAX_FORMULAS} weitere Formeln")
    return "\n".join(parts) + "\n"


def spreadsheet(source: Path) -> tuple[str, dict]:
    suffix = source.suffix.lower()
    if source.stat().st_size == 0:
        raise ConversionError("Datei ist leer (0 Byte)")
    sheets = []
    if suffix in (".xlsx", ".xlsm"):
        import openpyxl

        try:
            values = openpyxl.load_workbook(source, data_only=True, read_only=False)
            formulas = openpyxl.load_workbook(source, data_only=False, read_only=False)
        except Exception as exc:
            raise ConversionError("Excel-Datei ist beschädigt oder verschlüsselt") from exc
        for ws in values.worksheets:
            fs = formulas[ws.title]
            grid, found = {}, []
            for row in fs.iter_rows():
                for cell in row:
                    if cell.value is None:
                        continue
                    shown = ws.cell(row=cell.row, column=cell.column).value
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        found.append((cell.coordinate, cell.value))
                        # Files saved by tools other than Excel may lack cached results.
                        grid[(cell.row, cell.column)] = shown if shown is not None else cell.value
                    else:
                        grid[(cell.row, cell.column)] = shown
            sheets.append(_sheet_markdown(ws.title, ws.sheet_state != "visible", grid, found))
    elif suffix == ".xls":
        import xlrd

        try:
            # Read normally first: xlrd's mmap fails on iCloud placeholders instead of downloading them.
            book = xlrd.open_workbook(file_contents=source.read_bytes())
        except Exception as exc:
            raise ConversionError("Excel-Datei (.xls) ist beschädigt oder verschlüsselt") from exc
        for ws in book.sheets():
            grid = {}
            for r in range(ws.nrows):
                for c in range(ws.ncols):
                    cell = ws.cell(r, c)
                    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    value = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            value = xlrd.xldate.xldate_as_datetime(value, book.datemode)
                        except Exception:
                            pass
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        value = bool(value)
                    elif cell.ctype == xlrd.XL_CELL_ERROR:
                        value = xlrd.error_text_from_code.get(value, "#FEHLER")
                    grid[(r + 1, c + 1)] = value
            sheets.append(_sheet_markdown(ws.name, ws.visibility != 0, grid, []))
        sheets.append("[Hinweis: Altes .xls-Format – nur Werte, Formeln sind nicht auslesbar.]\n")
    else:  # CSV: guess encoding and delimiter instead of assuming UTF-8 and commas
        raw = source.read_bytes()
        for encoding in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        try:
            dialect = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        grid = {(r, c): value for r, row in enumerate(csv.reader(io.StringIO(text), dialect), 1)
                for c, value in enumerate(row, 1) if value != ""}
        sheets.append(_sheet_markdown(source.stem, False, grid, []).replace("## Tabellenblatt", "## Tabelle", 1))
    return "\n".join(sheets), {"blaetter": len(sheets)}


# --- Images -----------------------------------------------------------------------

def image(source: Path, figures_out: Figures) -> tuple[str, dict]:
    if source.stat().st_size == 0:
        raise ConversionError("Datei ist leer (0 Byte)")
    data = source.read_bytes()
    text = ocr.recognize(data)
    name = figures_out.add_blob("Bild", data)
    look = figures_out.marker("Bilddatei", "das ganze Bild", name) + "\n" if name else ""
    return look + (("[Bilddatei – Text per OCR]\n\n" + text + "\n") if text else "[Bilddatei – kein Text erkannt]\n"), {}


def convert(source: Path, figures_folder: Path | None = None) -> tuple[str, dict, dict[str, bytes]]:
    """Markdown text, statistics and the figure files {name: data} to store in figures_folder
    (a path relative to the Markdown root; it is only used to name the place in the text)."""
    figures = Figures(figures_folder or Path(f"{source.stem}.abbildungen"))
    suffix = source.suffix.lower()
    if suffix == ".pdf":
        body, stats = pdf(source, figures)
    elif suffix in (".docx", ".pptx"):
        body, stats = office(source, figures)
    elif suffix in SHEETS:
        body, stats = spreadsheet(source)
    elif suffix in IMAGES:
        body, stats = image(source, figures)
    elif suffix in (".html", ".htm"):
        body, stats = html(source)
    else:
        raise ConversionError(f"Dateityp {suffix} wird nicht unterstützt")
    if figures.files:
        stats["abbildungen"] = len(figures.files)
        stats["abbildungen_ordner"] = figures.folder.as_posix()
    return body, stats, figures.files
