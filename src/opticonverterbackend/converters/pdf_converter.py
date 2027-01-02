"""PDF conversion, compression, page rendering, and editable Word export."""

import json
import math
import shutil
import zipfile
from pathlib import Path

import xlsxwriter
from pypdf import PdfReader, PdfWriter

from .common import MAX_IMAGE_PIXELS, ConversionFailure, run, tool


def pdf_merge(sources, output):
    """Merge two or more PDF paths into one PDF in the given order."""
    if len(sources) < 2:
        raise ConversionFailure("Upload at least two PDF files in the files field.")
    writer = PdfWriter()
    for source in sources:
        try:
            reader = PdfReader(str(source))
            if reader.is_encrypted:
                raise ConversionFailure("Encrypted PDFs cannot be merged.")
            for page in reader.pages:
                writer.add_page(page)
        except ConversionFailure:
            raise
        except Exception as exc:
            raise ConversionFailure(f"Could not read {Path(source).name} as a valid PDF.") from exc
    with Path(output).open("wb") as stream:
        writer.write(stream)


def pdf_split(source, output, start, end):
    """Write an inclusive, one-based page range from a PDF to a new PDF."""
    try:
        reader = PdfReader(str(source))
        if reader.is_encrypted:
            raise ConversionFailure("Encrypted PDFs cannot be split.")
        start, end = int(start), int(end)
    except ConversionFailure:
        raise
    except (TypeError, ValueError) as exc:
        raise ConversionFailure("Start and end must be whole page numbers.") from exc
    if start < 1 or end < start or end > len(reader.pages):
        raise ConversionFailure("The page range is invalid.")
    writer = PdfWriter()
    for page in reader.pages[start - 1 : end]:
        writer.add_page(page)
    with Path(output).open("wb") as stream:
        writer.write(stream)


def pdf_pages(source, output, target, output_stem=None):
    prefix = output.parent / "page"
    extension = "jpg" if target in {".jpg", ".jpeg"} else "png"
    args = [tool("pdftoppm"), "-r", "150", "-jpeg" if extension == "jpg" else "-png"]
    args.extend([str(source), str(prefix)])
    run(args, capture_stdout=False)
    pages = sorted(
        output.parent.glob(f"page-*.{extension}"), key=lambda path: int(path.stem.split("-")[-1])
    )
    if not pages:
        raise ConversionFailure("No pages were rendered from this PDF.")
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, page in enumerate(pages, 1):
            archive.write(page, f"{output_stem or source.stem}-{index}.{extension}")


def pdf_compress(source, output, strength=None):
    compressed = output.with_name("compression-candidate.pdf")
    options = ["-dPDFSETTINGS=/ebook"]
    if strength is not None:
        # A reduction percentage is a target. Image resolution controls the tradeoff.
        dpi = max(72, round(300 - 2.6 * strength))
        options = [
            "-dPDFSETTINGS=/printer" if strength < 25 else "-dPDFSETTINGS=/ebook",
            "-dDownsampleColorImages=true",
            "-dDownsampleGrayImages=true",
            f"-dColorImageResolution={dpi}",
            f"-dGrayImageResolution={dpi}",
            "-dColorImageDownsampleThreshold=1.0",
            "-dGrayImageDownsampleThreshold=1.0",
        ]
    run(
        [
            tool("gs"),
            "-sDEVICE=pdfwrite",
            "-dCompatibilityLevel=1.4",
            *options,
            "-dNOPAUSE",
            "-dQUIET",
            "-dBATCH",
            f"-sOutputFile={compressed}",
            str(source),
        ],
        capture_stdout=False,
    )
    shutil.copyfile(
        compressed if compressed.stat().st_size < source.stat().st_size else source, output
    )


def pdf_to_editable_docx(source, output, directory):
    import fitz

    from ..convert_pdf_to_docx import convert, ocr_tsv_to_text

    pdf = fitz.open(source)
    ocr_pages = [""] * pdf.page_count
    ocr_layout_pages = [""] * pdf.page_count
    try:
        for index, page in enumerate(pdf):
            if page.get_text().strip():
                continue
            _check_page_raster_size(page, 180)
            prefix = Path(directory) / f"ocr-page-{index + 1}"
            run(
                [
                    tool("pdftoppm"),
                    "-f",
                    str(index + 1),
                    "-l",
                    str(index + 1),
                    "-r",
                    "180",
                    "-png",
                    str(source),
                    str(prefix),
                ],
                capture_stdout=False,
            )
            rendered = next(Path(directory).glob(f"ocr-page-{index + 1}-*.png"), None)
            if rendered:
                result = run(
                    [tool("tesseract"), str(rendered), "stdout", "tsv"],
                    capture_stdout=True,
                )
                ocr_layout_pages[index] = result.stdout.decode(errors="replace")
                ocr_pages[index] = ocr_tsv_to_text(ocr_layout_pages[index])
    finally:
        pdf.close()

    if any(page.strip() for page in ocr_pages):
        ocr_path = Path(directory) / "ocr.txt"
        ocr_path.write_text("\f".join(ocr_pages), encoding="utf-8")
        ocr_layout_path = Path(directory) / "ocr-layout.json"
        ocr_layout_path.write_text(json.dumps(ocr_layout_pages), encoding="utf-8")
        convert(source, output, str(ocr_path), str(ocr_layout_path))
    else:
        convert(source, output)


def pdf_to_excel(source, output, directory):
    import fitz

    pdf = fitz.open(source)
    if not pdf.page_count:
        pdf.close()
        raise ConversionFailure("This PDF contains no pages to export.")
    workbook = xlsxwriter.Workbook(
        str(output),
        {"constant_memory": True, "strings_to_urls": False},
    )
    extracted_rows = 0
    try:
        for page_index, page in enumerate(pdf, 1):
            worksheet = workbook.add_worksheet(f"Page {page_index}")
            row_index = 0
            tables = page.find_tables().tables
            for table in tables:
                rows = table.extract()
                column_count = max((len(cells) for cells in rows), default=0)
                nonempty_columns = [
                    column
                    for column in range(column_count)
                    if any(
                        column < len(cells) and str(cells[column] or "").strip() for cells in rows
                    )
                ]
                for cells in rows:
                    worksheet.write_row(
                        row_index,
                        0,
                        [
                            cells[column] or "" if column < len(cells) else ""
                            for column in nonempty_columns
                        ],
                    )
                    row_index += 1
                    extracted_rows += 1
                row_index += 1

            if row_index:
                continue
            page_text = page.get_text("text", sort=True).strip()
            if page_text:
                for line in page_text.splitlines():
                    if line.strip():
                        worksheet.write(row_index, 0, line.strip())
                        row_index += 1
                        extracted_rows += 1
                continue

            _check_page_raster_size(page, 144)
            rendered = Path(directory) / f"ocr-page-{page_index}.png"
            page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False).save(rendered)
            result = run(
                [tool("tesseract"), str(rendered), "stdout", "tsv"],
                capture_stdout=True,
            )
            for cells in _ocr_tsv_rows(result.stdout.decode(errors="replace")):
                worksheet.write_row(row_index, 0, cells)
                row_index += 1
                extracted_rows += 1
    finally:
        pdf.close()
        workbook.close()

    if not extracted_rows:
        Path(output).unlink(missing_ok=True)
        raise ConversionFailure("No readable text or tables were found in this PDF.")


def _ocr_tsv_rows(tsv):
    import csv
    from collections import defaultdict
    from io import StringIO

    lines = defaultdict(list)
    for word in csv.DictReader(StringIO(tsv), delimiter="\t"):
        if word.get("level") != "5" or not word.get("text", "").strip():
            continue
        try:
            left = int(word["left"])
            width = int(word["width"])
            height = int(word["height"])
        except (KeyError, ValueError):
            continue
        key = (
            word.get("page_num"),
            word.get("block_num"),
            word.get("par_num"),
            word.get("line_num"),
        )
        lines[key].append((left, width, height, word["text"].strip()))

    rows = []
    for words in lines.values():
        words.sort(key=lambda word: word[0])
        cells = []
        current = ""
        previous_right = None
        for left, width, height, text in words:
            gap = left - previous_right if previous_right is not None else 0
            if current and gap > max(18, height * 2):
                cells.append(current)
                current = text
            else:
                current = f"{current} {text}".strip()
            previous_right = left + width
        if current:
            cells.append(current)
        rows.append(cells)
    return rows


def _check_page_raster_size(page, dpi):
    scale = dpi / 72
    width = math.ceil(page.rect.width * scale)
    height = math.ceil(page.rect.height * scale)
    if width * height > MAX_IMAGE_PIXELS:
        raise ConversionFailure("Scanned PDF pages over 40 megapixels can't be processed.")


def output_extension(source_ext, target):
    if source_ext == ".pdf" and target in {".jpg", ".jpeg", ".png"}:
        return ".zip"
    return target
