"""Extended PDF page, security, annotation, OCR, and export operations."""

import csv
import json
import math
import re
import zipfile
from io import BytesIO, StringIO
from pathlib import Path

import pymupdf
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas

from .common import ConversionFailure, run, tool

MAX_PDF_PAGES = 200
MAX_PDF_ANNOTATIONS = 100


def split_ranges(source, output, ranges, interval, size_limit):
    reader = PdfReader(str(source))
    if reader.is_encrypted:
        raise ConversionFailure("Encrypted PDFs cannot be split.")
    count = len(reader.pages)
    if interval:
        if ranges or not re.fullmatch(r"[1-9][0-9]{0,5}", interval):
            raise ConversionFailure("Choose a positive whole number of pages per file.")
        step = int(interval)
        if (count + step - 1) // step > MAX_PDF_PAGES:
            raise ConversionFailure("Choose a larger interval to produce at most 200 files.")
        parts = [(i, min(count, i + step - 1)) for i in range(1, count + 1, step)]
    else:
        if not 1 <= len(ranges) <= 10:
            raise ConversionFailure("Choose between 1 and 10 page ranges.")
        parts = []
        for item in ranges:
            if not re.fullmatch(r"[0-9]{1,6}-[0-9]{1,6}", item):
                raise ConversionFailure("Enter whole page numbers for each range.")
            start, end = map(int, item.split("-"))
            if not 1 <= start <= end <= count:
                raise ConversionFailure(f"Choose a valid range between 1 and {count}.")
            parts.append((start, end))
    with zipfile.ZipFile(output, "w") as archive:
        for index, (start, end) in enumerate(parts, 1):
            writer = PdfWriter()
            for page in reader.pages[start - 1 : end]:
                writer.add_page(page)
            stream = BytesIO()
            writer.write(stream)
            if archive.fp.tell() + stream.tell() > size_limit:
                raise ConversionFailure("The split files exceed the output size limit.")
            archive.writestr(f"part-{index}-pages-{start}-{end}.pdf", stream.getbuffer())


def rotate_selected_pages(source, output, selections):
    reader = PdfReader(str(source))
    if reader.is_encrypted:
        raise ConversionFailure("Encrypted PDFs cannot be rotated.")
    if not 1 <= len(selections) <= MAX_PDF_PAGES:
        raise ConversionFailure("Select between 1 and 200 pages to rotate.")
    rotations = {}
    for item in selections:
        if not re.fullmatch(r"[1-9][0-9]{0,5}:(90|180|270)", item):
            raise ConversionFailure("Choose a page and a quarter-turn rotation.")
        number, angle = map(int, item.split(":"))
        if number > len(reader.pages) or number in rotations:
            raise ConversionFailure("Choose distinct pages in the document.")
        rotations[number] = angle
    writer = PdfWriter()
    for number, page in enumerate(reader.pages, 1):
        if number in rotations:
            page.rotate(rotations[number])
        writer.add_page(page)
    writer.write(str(output))


def _open_pdf(source):
    try:
        document = pymupdf.open(source)
    except Exception as exc:
        raise ConversionFailure("Could not read this as a valid PDF.") from exc
    if document.is_encrypted:
        document.close()
        raise ConversionFailure("Encrypted PDFs are not supported by this tool.")
    if not document.page_count:
        document.close()
        raise ConversionFailure("This PDF contains no pages.")
    if document.page_count > MAX_PDF_PAGES:
        document.close()
        raise ConversionFailure(f"PDF tools support up to {MAX_PDF_PAGES} pages at a time.")
    return document


def pdf_organize(source, output, pages):
    reader = PdfReader(str(source))
    if reader.is_encrypted:
        raise ConversionFailure("Encrypted PDFs are not supported by this tool.")
    try:
        order = [int(value.strip()) for value in pages.split(",") if value.strip()]
    except ValueError as exc:
        raise ConversionFailure("Enter page numbers separated by commas.") from exc
    if not order or len(order) > MAX_PDF_PAGES:
        raise ConversionFailure("Keep at least one page and no more than 200 pages.")
    if len(set(order)) != len(order) or min(order) < 1 or max(order) > len(reader.pages):
        raise ConversionFailure("Page numbers must be unique and within this PDF.")
    writer = PdfWriter()
    for page_number in order:
        writer.add_page(reader.pages[page_number - 1])
    with Path(output).open("wb") as stream:
        writer.write(stream)


def pdf_add_page_numbers(source, output, start, prefix, position):
    try:
        start = int(start)
    except (TypeError, ValueError) as exc:
        raise ConversionFailure("The starting page number must be a whole number.") from exc
    if not 1 <= start <= 1_000_000:
        raise ConversionFailure("The starting page number must be between 1 and 1,000,000.")
    positions = {
        "bottom-center": (0.5, 24),
        "bottom-right": (0.95, 24),
        "top-center": (0.5, -24),
        "top-right": (0.95, -24),
    }
    if position not in positions:
        raise ConversionFailure("Choose a supported page-number position.")
    document = _open_pdf(source)
    try:
        reader = PdfReader(str(source))
        if reader.is_encrypted:
            raise ConversionFailure("Encrypted PDFs are not supported by this tool.")
        writer = PdfWriter()
        for index, page in enumerate(document):
            width, height = page.rect.width, page.rect.height
            x_ratio, y_offset = positions[position]
            y = height - abs(y_offset) if y_offset < 0 else y_offset
            overlay_stream = BytesIO()
            canvas = Canvas(overlay_stream, pagesize=(width, height))
            canvas.setFont("Helvetica", 10)
            label = f"{prefix}{start + index}"
            if position.endswith("right"):
                canvas.drawRightString(width * x_ratio, y, label)
            else:
                canvas.drawCentredString(width * x_ratio, y, label)
            canvas.save()
            overlay_stream.seek(0)
            overlay = PdfReader(overlay_stream).pages[0]
            source_page = reader.pages[index]
            source_page.merge_page(overlay)
            writer.add_page(source_page)
        with Path(output).open("wb") as stream:
            writer.write(stream)
    finally:
        document.close()


def pdf_protect(source, output, password):
    if len(password) < 8:
        raise ConversionFailure("Choose a password with at least 8 characters.")
    reader = PdfReader(str(source))
    if reader.is_encrypted:
        raise ConversionFailure("This PDF is already password-protected.")
    writer = PdfWriter()
    writer.append_pages_from_reader(reader)
    if reader.metadata:
        writer.add_metadata(
            {
                key: value
                for key, value in reader.metadata.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        )
    writer.encrypt(password, algorithm="AES-256")
    with Path(output).open("wb") as stream:
        writer.write(stream)


def pdf_crop(source, output, top, right, bottom, left):
    margins = []
    try:
        margins = [float(value) for value in (top, right, bottom, left)]
    except (TypeError, ValueError) as exc:
        raise ConversionFailure("Enter valid crop margins in points.") from exc
    if any(not math.isfinite(value) or value < 0 for value in margins):
        raise ConversionFailure("Crop margins must be non-negative finite numbers.")
    document = _open_pdf(source)
    try:
        for page in document:
            rect = page.rect
            crop = pymupdf.Rect(
                rect.x0 + margins[3],
                rect.y0 + margins[0],
                rect.x1 - margins[1],
                rect.y1 - margins[2],
            )
            if crop.width < 1 or crop.height < 1:
                raise ConversionFailure(
                    "Crop margins must leave at least 1 point in each direction."
                )
            page.set_cropbox(crop)
        document.save(output, garbage=4, deflate=True)
    finally:
        document.close()


def pdf_ocr_searchable(source, output, directory):
    document = _open_pdf(source)
    try:
        for index, page in enumerate(document):
            if page.get_text().strip():
                continue
            scale = 200 / 72
            width = math.ceil(page.rect.width * scale)
            height = math.ceil(page.rect.height * scale)
            if width * height > 40_000_000:
                raise ConversionFailure("Scanned PDF pages over 40 megapixels can't be processed.")
            image_path = Path(directory) / f"ocr-page-{index + 1}.png"
            page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).save(image_path)
            result = run([tool("tesseract"), str(image_path), "stdout", "tsv"])
            rows = csv.DictReader(StringIO(result.stdout.decode(errors="replace")), delimiter="\t")
            x_scale = page.rect.width / width
            y_scale = page.rect.height / height
            recognized_words = 0
            for row in rows:
                if row.get("level") != "5" or not row.get("text", "").strip():
                    continue
                try:
                    left = int(row["left"]) * x_scale
                    top = int(row["top"]) * y_scale
                    box_width = int(row["width"]) * x_scale
                    box_height = int(row["height"]) * y_scale
                except (KeyError, TypeError, ValueError):
                    continue
                if box_width <= 0 or box_height <= 0:
                    continue
                word = row["text"].strip()
                font_size = min(
                    max(3, box_height * 0.8),
                    max(3, box_width / (0.6 * len(word))),
                )
                page.insert_text(
                    (left, top + box_height * 0.85),
                    word,
                    fontsize=font_size,
                    render_mode=3,
                )
                recognized_words += 1
            if not recognized_words:
                raise ConversionFailure(f"OCR did not recognize readable text on page {index + 1}.")
        document.save(output, garbage=4, deflate=True)
    finally:
        document.close()


def pdf_repair(source, output):
    run(
        [
            tool("gs"),
            "-sDEVICE=pdfwrite",
            "-dCompatibilityLevel=1.7",
            "-dNOPAUSE",
            "-dBATCH",
            "-dQUIET",
            "-dPDFSTOPONERROR=false",
            f"-sOutputFile={output}",
            str(source),
        ],
        capture_stdout=False,
    )
    document = _open_pdf(output)
    document.close()


def pdf_compare(first, second, output):
    from PIL import Image, ImageChops, ImageDraw

    left_doc, right_doc = _open_pdf(first), _open_pdf(second)
    try:
        width, height = 420, 560
        page_count = max(left_doc.page_count, right_doc.page_count)
        report = pymupdf.open()
        for index in range(page_count):
            panel_images = []
            for document in (left_doc, right_doc):
                if index >= document.page_count:
                    image = Image.new("RGB", (width, height), "white")
                else:
                    page = document[index]
                    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
                    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
                    image.thumbnail((width, height))
                    panel = Image.new("RGB", (width, height), "white")
                    panel.paste(image, ((width - image.width) // 2, (height - image.height) // 2))
                    image = panel
                panel_images.append(image)
            difference = ImageChops.difference(panel_images[0], panel_images[1]).convert("RGB")
            heatmap = Image.new("RGB", (width, height), "white")
            heatmap = Image.blend(heatmap, difference, 0.85)
            page_image = Image.new("RGB", (width * 3, height + 36), "white")
            page_image.paste(panel_images[0], (0, 36))
            page_image.paste(panel_images[1], (width, 36))
            page_image.paste(heatmap, (width * 2, 36))
            ImageDraw.Draw(page_image).text(
                (12, 10),
                f"PDF A - page {index + 1}     PDF B - page {index + 1}     Difference",
                fill="black",
            )
            page = report.new_page(width=width * 3, height=height + 36)
            page_image_bytes = BytesIO()
            page_image.save(page_image_bytes, format="PNG")
            page.insert_image(page.rect, stream=page_image_bytes.getvalue())
        report.save(output, garbage=4, deflate=True)
        report.close()
    finally:
        left_doc.close()
        right_doc.close()


def pdf_to_pptx(source, output, mode, directory):
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Inches, Pt

    if mode not in {"visual", "editable"}:
        raise ConversionFailure("Choose visual or editable PowerPoint output.")
    document = _open_pdf(source)
    try:
        first_rect = document[0].rect
        slide_width_inches = 13.333
        slide_height_inches = slide_width_inches * first_rect.height / first_rect.width
        if slide_height_inches > 13.333:
            slide_height_inches = 13.333
            slide_width_inches = slide_height_inches * first_rect.width / first_rect.height
        presentation = Presentation()
        presentation.slide_width = Inches(slide_width_inches)
        presentation.slide_height = Inches(slide_height_inches)
        blank_layout = presentation.slide_layouts[6]
        for page in document:
            slide = presentation.slides.add_slide(blank_layout)
            scale = slide_width_inches / page.rect.width
            x_offset = max(0, (slide_width_inches - page.rect.width * scale) / 2)
            y_offset = max(0, (slide_height_inches - page.rect.height * scale) / 2)
            if mode == "visual":
                image_path = Path(directory) / f"slide-{page.number + 1}.png"
                page.get_pixmap(matrix=pymupdf.Matrix(1.5, 1.5), alpha=False).save(image_path)
                slide.shapes.add_picture(
                    str(image_path),
                    Inches(x_offset),
                    Inches(y_offset),
                    width=Inches(page.rect.width * scale),
                    height=Inches(page.rect.height * scale),
                )
                continue
            for block in page.get_text("dict")["blocks"]:
                if block.get("type") == 1 and block.get("image"):
                    rect = pymupdf.Rect(block["bbox"])
                    if rect.width > 0 and rect.height > 0:
                        slide.shapes.add_picture(
                            BytesIO(block["image"]),
                            Inches(x_offset + rect.x0 * scale),
                            Inches(y_offset + rect.y0 * scale),
                            width=Inches(rect.width * scale),
                            height=Inches(rect.height * scale),
                        )
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        text = span.get("text", "").strip()
                        if not text:
                            continue
                        x0, y0, x1, y1 = span["bbox"]
                        box = slide.shapes.add_textbox(
                            Inches(x_offset + x0 * scale),
                            Inches(y_offset + y0 * scale),
                            Inches(max(0.05, (x1 - x0) * scale)),
                            Inches(max(0.08, (y1 - y0) * scale)),
                        )
                        box.text_frame.vertical_anchor = MSO_ANCHOR.MIDDLE
                        paragraph = box.text_frame.paragraphs[0]
                        paragraph.alignment = PP_ALIGN.LEFT
                        run = paragraph.runs[0] if paragraph.runs else paragraph.add_run()
                        run.text = text
                        run.font.size = Pt(max(5, span.get("size", 10) * scale * 72))
                        color = span.get("color", 0)
                        run.font.color.rgb = RGBColor(
                            (color >> 16) & 255, (color >> 8) & 255, color & 255
                        )
        presentation.save(output)
    finally:
        document.close()


def pdf_to_pdfa(source, output, directory):
    profile = Path("/usr/share/color/icc/ghostscript/srgb.icc")
    if not profile.is_file():
        raise ConversionFailure("An sRGB ICC profile is required for PDF/A conversion.")
    definition = Path(directory) / "PDFA_def.ps"
    definition.write_text(
        "%!\n"
        f"/ICCProfile ({profile}) def\n"
        "[/_objdef {icc_PDFA} /type /stream /OBJ pdfmark\n"
        "[{icc_PDFA} << /N 3 >> /PUT pdfmark\n"
        "[{icc_PDFA} ICCProfile (r) file /PUT pdfmark\n"
        "[/_objdef {OutputIntent_PDFA} /type /dict /OBJ pdfmark\n"
        "[{OutputIntent_PDFA} << /Type /OutputIntent /S /GTS_PDFA1 "
        "/DestOutputProfile {icc_PDFA} /OutputConditionIdentifier (sRGB) >> /PUT pdfmark\n"
        "[{Catalog} <</OutputIntents [ {OutputIntent_PDFA} ]>> /PUT pdfmark\n",
        encoding="ascii",
    )
    run(
        [
            tool("gs"),
            "-dPDFA=2",
            "-dBATCH",
            "-dNOPAUSE",
            "-dQUIET",
            "-sDEVICE=pdfwrite",
            "-dPDFACompatibilityPolicy=1",
            f"--permit-file-read={profile}",
            f"-sOutputFile={output}",
            str(definition),
            str(source),
        ],
        capture_stdout=False,
    )
    document = _open_pdf(output)
    document.close()


def pdf_annotate(source, output, annotations, image_path=None):
    try:
        items = json.loads(annotations)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ConversionFailure("Annotations must be valid JSON.") from exc
    if not isinstance(items, list) or not items or len(items) > MAX_PDF_ANNOTATIONS:
        raise ConversionFailure(f"Add between 1 and {MAX_PDF_ANNOTATIONS} annotations.")
    document = _open_pdf(source)
    try:
        for item in items:
            if not isinstance(item, dict):
                raise ConversionFailure("Each annotation must be an object.")
            try:
                page_number = int(item.get("page", 1))
                x, y, width, height = [float(item[key]) for key in ("x", "y", "width", "height")]
            except (KeyError, TypeError, ValueError) as exc:
                raise ConversionFailure(
                    "Annotations need page, x, y, width, and height values."
                ) from exc
            if (
                page_number < 1
                or page_number > document.page_count
                or any(not math.isfinite(value) for value in (x, y, width, height))
                or width <= 0
                or height <= 0
            ):
                raise ConversionFailure("An annotation has invalid page or rectangle coordinates.")
            page = document[page_number - 1]
            rect = pymupdf.Rect(x, y, x + width, y + height)
            if not page.rect.contains(rect):
                raise ConversionFailure("Annotation rectangles must fit inside their PDF page.")
            color_value = item.get("color", "#d9252a")
            if (
                not isinstance(color_value, str)
                or len(color_value) != 7
                or not color_value.startswith("#")
            ):
                raise ConversionFailure("Annotation color must be a #RRGGBB value.")
            try:
                color = tuple(int(color_value[index : index + 2], 16) / 255 for index in (1, 3, 5))
            except ValueError as exc:
                raise ConversionFailure("Annotation color must be a #RRGGBB value.") from exc
            kind = item.get("type", "text")
            if kind == "text":
                text = str(item.get("text", "")).strip()
                if not text:
                    raise ConversionFailure("Text annotations cannot be empty.")
                page.insert_textbox(rect, text, fontsize=12, color=color)
            elif kind == "rectangle":
                page.draw_rect(rect, color=color, width=1.5)
            elif kind == "ellipse":
                page.draw_oval(rect, color=color, width=1.5)
            elif kind == "image" and image_path:
                page.insert_image(rect, filename=str(image_path), keep_proportion=True)
            else:
                raise ConversionFailure(
                    "Choose text, rectangle, ellipse, or upload an image annotation."
                )
        document.save(output, garbage=4, deflate=True)
    finally:
        document.close()


def pdf_redact(source, output, redactions):
    try:
        items = json.loads(redactions)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ConversionFailure("Redaction regions must be valid JSON.") from exc
    if not isinstance(items, list) or not items or len(items) > MAX_PDF_ANNOTATIONS:
        raise ConversionFailure(f"Add between 1 and {MAX_PDF_ANNOTATIONS} redaction regions.")
    document = _open_pdf(source)
    try:
        redacted_pages = set()
        for item in items:
            if not isinstance(item, dict):
                raise ConversionFailure("Each redaction region must be an object.")
            try:
                page_number = int(item["page"])
                rect = pymupdf.Rect(
                    float(item["x"]), float(item["y"]), float(item["right"]), float(item["bottom"])
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ConversionFailure(
                    "Redactions need page, x, y, right, and bottom values."
                ) from exc
            if (
                page_number < 1
                or page_number > document.page_count
                or not all(math.isfinite(value) for value in rect)
                or not rect.is_valid
                or rect.is_empty
            ):
                raise ConversionFailure(
                    "A redaction region has invalid page or rectangle coordinates."
                )
            page = document[page_number - 1]
            if not page.rect.contains(rect):
                raise ConversionFailure("Redaction regions must fit inside their PDF page.")
            page.add_redact_annot(rect, fill=(0, 0, 0), cross_out=False)
            redacted_pages.add(page_number - 1)
        for page_number in redacted_pages:
            document[page_number].apply_redactions(images=2, graphics=1, text=0)
        document.save(output, garbage=4, deflate=True)
    finally:
        document.close()


def pdf_sign_visual(source, output, signature_path, page_number, x, y, width, height):
    document = _open_pdf(source)
    try:
        rect = _validated_rect(document, page_number, x, y, width, height)
        document[int(page_number) - 1].insert_image(
            rect, filename=str(signature_path), keep_proportion=True
        )
        document.save(output, garbage=4, deflate=True)
    finally:
        document.close()


def pdf_sign_certificate(source, output, certificate_path, password):
    if not password:
        raise ConversionFailure("Enter the certificate password.")
    try:
        from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
        from pyhanko.sign import signers
    except ImportError as exc:
        raise ConversionFailure("Certificate signing is not available on this server.") from exc
    try:
        signer = signers.SimpleSigner.load_pkcs12(
            pfx_file=str(certificate_path),
            passphrase=password.encode(),
        )
        if signer is None:
            raise ConversionFailure(
                "The certificate could not be opened. Check the file and password."
            )
        with Path(source).open("rb") as input_stream, Path(output).open("wb") as output_stream:
            writer = IncrementalPdfFileWriter(input_stream)
            signer_config = signers.PdfSigner(
                signers.PdfSignatureMetadata(field_name="OptiConverterSignature"),
                signer=signer,
            )
            signer_config.sign_pdf(writer, output=output_stream)
    except ConversionFailure:
        raise
    except Exception as exc:
        raise ConversionFailure(
            "The PDF could not be signed with this PKCS#12 certificate."
        ) from exc


def _validated_rect(document, page_number, x, y, width, height):
    try:
        page_number = int(page_number)
        values = [float(value) for value in (x, y, width, height)]
    except (TypeError, ValueError) as exc:
        raise ConversionFailure("Enter a valid page number and signature position.") from exc
    if page_number < 1 or page_number > document.page_count:
        raise ConversionFailure("The signature page is outside this PDF.")
    if any(not math.isfinite(value) for value in values) or values[2] <= 0 or values[3] <= 0:
        raise ConversionFailure("Signature coordinates must be finite and size must be positive.")
    rect = pymupdf.Rect(values[0], values[1], values[0] + values[2], values[1] + values[3])
    if not document[page_number - 1].rect.contains(rect):
        raise ConversionFailure("The signature rectangle must fit inside the selected page.")
    return rect


def pdf_forms(source, output, mode, fields):
    document = _open_pdf(source)
    try:
        if mode == "fill":
            values = {}
            for line in fields.splitlines():
                if "=" not in line:
                    continue
                name, value = line.split("=", 1)
                if name.strip():
                    values[name.strip()] = value.strip()
            if not values:
                raise ConversionFailure("Enter form values as one field-name=value pair per line.")
            matched = set()
            for page in document:
                for widget in page.widgets() or []:
                    if widget.field_name in values:
                        widget.field_value = values[widget.field_name]
                        widget.update()
                        matched.add(widget.field_name)
            if not matched:
                raise ConversionFailure("No matching fillable form fields were found in this PDF.")
            document.save(output, garbage=4, deflate=True)
        elif mode == "create":
            try:
                specifications = json.loads(fields)
            except json.JSONDecodeError as exc:
                raise ConversionFailure("Form field specifications must be valid JSON.") from exc
            if not isinstance(specifications, list) or not specifications:
                raise ConversionFailure("Provide form fields as a JSON list.")
            for specification in specifications:
                if not isinstance(specification, dict):
                    raise ConversionFailure("Each form field must be an object.")
                try:
                    page_number = int(specification.get("page", 1))
                    x, y, width, height = [
                        float(specification[key]) for key in ("x", "y", "width", "height")
                    ]
                except (KeyError, TypeError, ValueError) as exc:
                    raise ConversionFailure(
                        "Form fields need page, x, y, width, and height values."
                    ) from exc
                name = str(specification.get("name", "")).strip()
                if not name:
                    raise ConversionFailure("Every form field needs a unique name.")
                rect = _validated_rect(document, page_number, x, y, width, height)
                widget = pymupdf.Widget()
                widget.field_name = name
                widget.field_label = str(specification.get("label", name))
                widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
                widget.rect = rect
                widget.text_fontsize = 10
                document[page_number - 1].add_widget(widget)
            document.save(output, garbage=4, deflate=True)
        else:
            raise ConversionFailure("Choose fill or create mode for PDF forms.")
    finally:
        document.close()


def pdf_to_markdown(source, output):
    document = _open_pdf(source)
    try:
        pages = []
        for index, page in enumerate(document, 1):
            text = page.get_text("text", sort=True).strip()
            pages.append(f"## Page {index}\n\n{text}" if text else f"## Page {index}\n\n")
        Path(output).write_text("\n\n---\n\n".join(pages), encoding="utf-8")
    finally:
        document.close()
