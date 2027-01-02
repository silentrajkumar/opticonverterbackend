import json
import shutil
import zipfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
import pymupdf
import pytest
from PIL import Image
from pptx import Presentation
from pypdf import PdfReader

from opticonverterbackend.app import app
from opticonverterbackend.converters import pdf_converter, pdf_tools


def create_pdf(path, labels=("Page one", "Page two")):
    document = pymupdf.open()
    for label in labels or ("",):
        page = document.new_page(width=612, height=792)
        if label:
            page.insert_text((50, 70), label)
    document.save(path)
    document.close()
    return path


def test_html_to_pdf_uses_only_visible_document_text():
    html = b"""<head><title>Exclude title</title></head>
    <h1>Meeting notes</h1><p>Research &amp; planning</p><script>exclude script</script>
    <img src="https://example.invalid/photo.png">"""
    response = app.test_client().post(
        "/convert?format=.pdf", data={"file": (BytesIO(html), "notes.html")}
    )
    assert response.status_code == 200
    text = PdfReader(BytesIO(response.data)).pages[0].extract_text()
    assert "Meeting notes" in text and "Research & planning" in text
    assert "exclude" not in text.lower()


def test_pdf_compression_strength_changes_image_resolution(tmp_path, monkeypatch):
    source = create_pdf(tmp_path / "source.pdf")
    commands = []

    def record_command(args, **kwargs):
        commands.append(args)
        (tmp_path / "compression-candidate.pdf").write_bytes(b"candidate")

    monkeypatch.setattr(pdf_converter, "run", record_command)
    monkeypatch.setattr(pdf_converter, "tool", lambda name: name)
    for strength in [None, 15, 65]:
        pdf_converter.pdf_compress(source, tmp_path / "out.pdf", strength)
    assert "-dPDFSETTINGS=/ebook" in commands[0]
    assert "-dColorImageResolution=261" in commands[1]
    assert "-dColorImageResolution=131" in commands[2]


def test_split_ranges_and_interval(tmp_path):
    source = create_pdf(tmp_path / "source.pdf", ("First", "Second", "Third"))
    client = app.test_client()
    for options, lengths in [
        ({"range": ["2-3", "1-1"]}, [2, 1]),
        ({"interval": "2"}, [2, 1]),
        ({"interval": "1"}, [1, 1, 1]),
    ]:
        response = client.post(
            "/pdf/split-ranges", data={**options, "file": (BytesIO(source.read_bytes()), "a.pdf")}
        )
        assert response.status_code == 200, response.data
        with zipfile.ZipFile(BytesIO(response.data)) as archive:
            assert [
                len(PdfReader(BytesIO(archive.read(item))).pages) for item in archive.namelist()
            ] == lengths


def test_rotate_specific_pages(tmp_path):
    source = create_pdf(tmp_path / "source.pdf", ("First", "Second", "Third"))
    response = app.test_client().post(
        "/pdf/rotate-pages",
        data={"file": (BytesIO(source.read_bytes()), "a.pdf"), "rotation": ["1:90", "3:270"]},
    )
    assert response.status_code == 200
    assert [page.rotation for page in PdfReader(BytesIO(response.data)).pages] == [90, 0, 270]


@pytest.mark.parametrize(
    "path,options",
    [
        ("split-ranges", {"interval": "0"}),
        ("split-ranges", {"range": ["2-1"]}),
        ("split-ranges", {"range": ["1-3"]}),
        ("rotate-pages", {"rotation": ["2:45"]}),
        ("rotate-pages", {"rotation": ["1:90", "1:180"]}),
    ],
)
def test_reject_invalid_page_choices(tmp_path, path, options):
    source = create_pdf(tmp_path / "source.pdf")
    response = app.test_client().post(
        f"/pdf/{path}", data={**options, "file": (BytesIO(source.read_bytes()), "a.pdf")}
    )
    assert response.status_code == 422


def test_pdf_organize_reorders_and_drops_pages(tmp_path):
    source = create_pdf(tmp_path / "source.pdf")
    output = tmp_path / "organized.pdf"

    pdf_tools.pdf_organize(source, output, "2,1")

    result = pymupdf.open(output)
    assert result.page_count == 2
    assert result[0].get_text().strip() == "Page two"
    assert result[1].get_text().strip() == "Page one"
    result.close()


def test_pdf_organize_rejects_duplicate_page_numbers(tmp_path):
    source = create_pdf(tmp_path / "source.pdf")

    try:
        pdf_tools.pdf_organize(source, tmp_path / "out.pdf", "1,1")
    except ValueError as error:
        assert "unique" in str(error)
    else:
        raise AssertionError("Duplicate page numbers should be rejected.")


def test_pdf_add_page_numbers_preserves_pages_and_adds_prefix(tmp_path):
    source = create_pdf(tmp_path / "source.pdf")
    output = tmp_path / "numbered.pdf"

    pdf_tools.pdf_add_page_numbers(source, output, "7", "Page ", "bottom-center")

    result = pymupdf.open(output)
    assert result.page_count == 2
    assert "Page 7" in result[0].get_text()
    assert "Page 8" in result[1].get_text()
    result.close()


def test_pdf_protect_uses_aes_and_wrong_password_fails(tmp_path):
    source = create_pdf(tmp_path / "source.pdf")
    output = tmp_path / "protected.pdf"

    pdf_tools.pdf_protect(source, output, "correct-horse")

    protected = PdfReader(output)
    assert protected.is_encrypted
    assert protected.decrypt("wrong-password") == 0
    assert protected.decrypt("correct-horse") == 2
    assert len(protected.pages) == 2


def test_pdf_crop_applies_margins_to_every_page(tmp_path):
    source = create_pdf(tmp_path / "source.pdf")
    output = tmp_path / "cropped.pdf"

    pdf_tools.pdf_crop(source, output, "10", "20", "30", "40")

    cropped = pymupdf.open(output)
    assert cropped[0].rect.width == 552
    assert cropped[0].rect.height == 752
    cropped.close()


def test_pdf_ocr_searchable_adds_invisible_text_layer(tmp_path, monkeypatch):
    source = create_pdf(tmp_path / "scan.pdf", labels=())
    document = pymupdf.open(source)
    image = Image.new("RGB", (612, 792), "white")
    image_bytes = BytesIO()
    image.save(image_bytes, format="PNG")
    document[0].insert_image(document[0].rect, stream=image_bytes.getvalue())
    source = source.with_name("scan-with-image.pdf")
    document.save(source)
    document.close()
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t50\t50\t100\t24\t95\tSEARCHABLE\n"
    )
    monkeypatch.setattr(pdf_tools, "tool", lambda _name: "tesseract")
    monkeypatch.setattr(
        pdf_tools,
        "run",
        lambda *_args, **_kwargs: type("Result", (), {"stdout": tsv.encode()})(),
    )
    output = tmp_path / "searchable.pdf"

    pdf_tools.pdf_ocr_searchable(source, output, tmp_path)

    searchable = pymupdf.open(output)
    assert "SEARCHABLE" in searchable[0].get_text()
    searchable.close()


@pytest.mark.skipif(
    not shutil.which("gs") or not Path("/usr/share/color/icc/ghostscript/srgb.icc").is_file(),
    reason="Ghostscript and its sRGB ICC profile are required.",
)
def test_pdf_repair_and_pdfa_conversion_create_readable_pdfs(tmp_path):
    source = create_pdf(tmp_path / "source.pdf", labels=("Repair this",))
    repaired = tmp_path / "repaired.pdf"
    pdfa = tmp_path / "pdfa.pdf"

    pdf_tools.pdf_repair(source, repaired)
    pdf_tools.pdf_to_pdfa(source, pdfa, tmp_path)

    assert pymupdf.open(repaired).page_count == 1
    assert pymupdf.open(pdfa).page_count == 1


def test_pdf_compare_creates_three_panel_report(tmp_path):
    first = create_pdf(tmp_path / "first.pdf", labels=("Version A",))
    second = create_pdf(tmp_path / "second.pdf", labels=("Version B",))
    output = tmp_path / "comparison.pdf"

    pdf_tools.pdf_compare(first, second, output)

    report = pymupdf.open(output)
    assert report.page_count == 1
    assert report[0].rect.width == 1260
    report.close()


def test_pdf_to_pptx_supports_visual_and_editable_modes(tmp_path):
    source = create_pdf(tmp_path / "source.pdf", labels=("Editable heading",))
    visual = tmp_path / "visual.pptx"
    editable = tmp_path / "editable.pptx"

    pdf_tools.pdf_to_pptx(source, visual, "visual", tmp_path)
    pdf_tools.pdf_to_pptx(source, editable, "editable", tmp_path)

    visual_slides = Presentation(visual)
    editable_slides = Presentation(editable)
    assert len(visual_slides.slides) == 1
    assert len(visual_slides.slides[0].shapes) == 1
    assert any(
        shape.has_text_frame and "Editable heading" in shape.text
        for shape in editable_slides.slides[0].shapes
    )


def test_pdf_annotate_and_redact_change_only_requested_region(tmp_path):
    source = create_pdf(tmp_path / "source.pdf", labels=("Visible secret",))
    annotated = tmp_path / "annotated.pdf"
    redacted = tmp_path / "redacted.pdf"

    pdf_tools.pdf_annotate(
        source,
        annotated,
        json.dumps(
            [
                {
                    "page": 1,
                    "x": 50,
                    "y": 100,
                    "width": 160,
                    "height": 30,
                    "type": "text",
                    "text": "Review note",
                }
            ]
        ),
    )
    pdf_tools.pdf_redact(
        source,
        redacted,
        json.dumps([{"page": 1, "x": 40, "y": 50, "right": 180, "bottom": 80}]),
    )

    annotation_doc = pymupdf.open(annotated)
    redacted_doc = pymupdf.open(redacted)
    assert "Review note" in annotation_doc[0].get_text()
    assert "Visible secret" not in redacted_doc[0].get_text()
    annotation_doc.close()
    redacted_doc.close()


def test_pdf_visual_signature_and_form_create_fill(tmp_path):
    source = create_pdf(tmp_path / "source.pdf", labels=("Form background",))
    signature = tmp_path / "signature.png"
    Image.new("RGBA", (120, 40), "navy").save(signature)
    signed = tmp_path / "signed.pdf"
    created = tmp_path / "created-form.pdf"
    filled = tmp_path / "filled-form.pdf"

    pdf_tools.pdf_sign_visual(source, signed, signature, "1", "50", "100", "120", "40")
    pdf_tools.pdf_forms(
        source,
        created,
        "create",
        json.dumps(
            [
                {
                    "page": 1,
                    "name": "applicant",
                    "label": "Applicant name",
                    "x": 50,
                    "y": 100,
                    "width": 200,
                    "height": 24,
                }
            ]
        ),
    )
    pdf_tools.pdf_forms(created, filled, "fill", "applicant=Ada Lovelace")

    assert pymupdf.open(signed).page_count == 1
    form = pymupdf.open(filled)
    widgets = list(form[0].widgets())
    assert len(widgets) == 1
    assert widgets[0].field_value == "Ada Lovelace"
    form.close()


def test_pdf_certificate_signature_creates_a_signature_field(tmp_path):
    source = create_pdf(tmp_path / "source.pdf", labels=("Sign this",))
    certificate = tmp_path / "signer.p12"
    output = tmp_path / "certificate-signed.pdf"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OptiConverter test signer")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate.write_bytes(
        pkcs12.serialize_key_and_certificates(
            b"test",
            key,
            cert,
            None,
            serialization.BestAvailableEncryption(b"test-password"),
        )
    )

    pdf_tools.pdf_sign_certificate(source, output, certificate, "test-password")

    assert "OptiConverterSignature" in (PdfReader(output).get_fields() or {})


def test_pdf_to_markdown_keeps_page_boundaries(tmp_path):
    source = create_pdf(tmp_path / "source.pdf")
    output = tmp_path / "source.md"

    pdf_tools.pdf_to_markdown(source, output)

    markdown = output.read_text(encoding="utf-8")
    assert "## Page 1" in markdown
    assert "## Page 2" in markdown
    assert "Page one" in markdown


def test_pdf_tool_routes_accept_uploads_and_return_named_downloads(tmp_path):
    source = create_pdf(tmp_path / "source.pdf")
    client = app.test_client()

    organized = client.post(
        "/pdf/organize",
        data={"file": (BytesIO(source.read_bytes()), "source.pdf"), "pages": "2,1"},
    )
    assert organized.status_code == 200
    assert "organized.pdf" in organized.headers["Content-Disposition"]
    assert len(PdfReader(BytesIO(organized.data)).pages) == 2
    organized.close()

    markdown = client.post(
        "/pdf/to-markdown",
        data={"file": (BytesIO(source.read_bytes()), "source.pdf")},
    )
    assert markdown.status_code == 200
    assert "markdown.md" in markdown.headers["Content-Disposition"]
    assert b"## Page 1" in markdown.data
    markdown.close()
