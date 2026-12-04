from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import fitz
from PIL import Image, ImageDraw
import pytest
from pypdf import PdfReader, PdfWriter

from opticonverterbackend.app import app


def test_legacy_modules_reexport_package_apis():
    import ai_converter as legacy_ai_converter
    import convert_pdf_to_docx as legacy_pdf_converter

    from opticonverterbackend import ai_converter, convert_pdf_to_docx

    assert legacy_ai_converter.convert_file is ai_converter.convert_file
    assert legacy_pdf_converter.convert is convert_pdf_to_docx.convert


def test_media_converter_dispatches_video_and_audio(monkeypatch):
    from opticonverterbackend import ai_converter

    calls = []
    monkeypatch.setattr(
        ai_converter,
        "video_convert",
        lambda *args: calls.append(("video", args)),
    )
    monkeypatch.setattr(
        ai_converter,
        "audio_convert",
        lambda *args: calls.append(("audio", args)),
    )

    ai_converter.media_convert("input.mp4", "output.mp3", ".mp4", ".mp3", 20, 75)
    ai_converter.media_convert("input.wav", "output.mp3", ".wav", ".mp3", 20, 75)

    assert calls == [
        ("video", ("input.mp4", "output.mp3", ".mp4", ".mp3", 20, 75)),
        ("audio", ("input.wav", "output.mp3", ".wav", ".mp3", 20)),
    ]


def test_ogg_audio_conversion_uses_vorbis_quality_mode(monkeypatch):
    from opticonverterbackend.converters import audio_converter, video_converter

    commands = []
    monkeypatch.setattr(audio_converter, "tool", lambda name: name)
    monkeypatch.setattr(video_converter, "tool", lambda name: name)
    monkeypatch.setattr(
        audio_converter,
        "run",
        lambda command, **_kwargs: commands.append(command),
    )
    monkeypatch.setattr(
        video_converter,
        "run",
        lambda command, **_kwargs: commands.append(command),
    )

    audio_converter.audio_convert("input.wav", "output.ogg", ".wav", ".ogg", 30)
    video_converter.video_convert("input.mp4", "output.ogg", ".mp4", ".ogg", 30)

    assert len(commands) == 2
    for command in commands:
        assert command[command.index("-c:a") + 1] == "libvorbis"
        assert "-q:a" in command
        assert "-b:a" not in command


def test_health_endpoint():
    response = app.test_client().get("/health")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_formats_cache_briefly_but_conversion_downloads_are_not_cached(monkeypatch):
    import opticonverterbackend.app as app_module

    client = app.test_client()
    formats = client.get("/formats")
    assert formats.headers["Cache-Control"] == "public, max-age=300, stale-while-revalidate=60"

    monkeypatch.setattr(
        app_module,
        "convert_file",
        lambda _source, output, *_args, **_kwargs: Path(output).write_bytes(b"converted"),
    )
    converted = client.post(
        "/convert?format=.png",
        data={"file": (BytesIO(b"input"), "sample.png")},
    )
    assert converted.status_code == 200
    assert converted.headers["Cache-Control"] == "no-store"
    converted.close()


@pytest.mark.parametrize(
    ("message", "filename", "expected_format"),
    [
        ("Please convert this PDF to Word", "report.pdf", ".docx"),
        ("Save this as a PNG image", "photo.jpg", ".png"),
        ("Make this file smaller", "clip.mp4", ".compress"),
    ],
)
def test_ai_chat_resolves_supported_conversion_requests(message, filename, expected_format):
    response = app.test_client().post(
        "/ai/chat",
        json={"message": message, "filename": filename},
    )

    assert response.status_code == 200
    result = response.get_json()
    assert result["action"] == "convert"
    assert result["format"] == expected_format
    assert result["compress"] is (expected_format == ".compress")


@pytest.mark.parametrize(
    ("message", "filename", "expected_format"),
    [
        ("Resize this photo", "photo.avif", ".resize"),
        ("Convert this image to AVIF", "photo.png", ".avif"),
        ("Convert this PDF to Excel", "report.pdf", ".xlsx"),
        ("Make this WAV smaller", "audio.wav", ".compress"),
        ("Make this AVI smaller", "video.avi", ".compress"),
        ("Make this OPUS smaller", "audio.opus", ".compress"),
    ],
)
def test_ai_chat_resolves_new_conversion_requests(message, filename, expected_format):
    response = app.test_client().post(
        "/ai/chat",
        json={"message": message, "filename": filename},
    )

    assert response.status_code == 200
    assert response.get_json()["format"] == expected_format


def test_avif_output_and_image_resizing():
    client = app.test_client()
    image = BytesIO()
    Image.new("RGB", (200, 100), "navy").save(image, format="PNG")

    avif = client.post(
        "/convert?format=.avif",
        data={"file": (BytesIO(image.getvalue()), "photo.png")},
    )
    assert avif.status_code == 200
    with Image.open(BytesIO(avif.data)) as converted:
        assert converted.format == "AVIF"
        assert converted.size == (200, 100)

    avif_input = BytesIO()
    Image.new("RGB", (200, 100), "navy").save(avif_input, format="AVIF")
    png = client.post(
        "/convert?format=.png",
        data={"file": (BytesIO(avif_input.getvalue()), "photo.avif")},
    )
    assert png.status_code == 200
    with Image.open(BytesIO(png.data)) as converted:
        assert converted.format == "PNG"

    resized = client.post(
        "/convert?format=.png&resize=any&width=80&height=60&resize_mode=crop",
        data={"file": (BytesIO(image.getvalue()), "photo.png")},
    )
    assert resized.status_code == 200
    with Image.open(BytesIO(resized.data)) as converted:
        assert converted.size == (80, 60)

    invalid = client.post(
        "/convert?format=.png&resize=any&width=8192&height=8192",
        data={"file": (BytesIO(image.getvalue()), "photo.png")},
    )
    assert invalid.status_code == 422
    assert "40 megapixels" in invalid.get_json()["detail"]


def test_image_conversion_rejects_large_dimensions_before_decoding(tmp_path, monkeypatch):
    from opticonverterbackend.converters import image_converter
    from opticonverterbackend.converters.common import ConversionFailure

    source = tmp_path / "large.png"
    output = tmp_path / "output.jpg"
    Image.new("RGB", (4, 2), "navy").save(source)
    monkeypatch.setattr(image_converter, "MAX_IMAGE_PIXELS", 7)
    monkeypatch.setattr(
        image_converter.ImageOps,
        "exif_transpose",
        lambda _image: pytest.fail("The oversized image should be rejected before decoding."),
    )

    with pytest.raises(ConversionFailure, match="40 megapixels"):
        image_converter.image_convert(source, output, ".jpg", 85)


def test_pdf_to_excel_extracts_digital_text():
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "Quarterly revenue")
    response = app.test_client().post(
        "/convert?format=.xlsx",
        data={"file": (BytesIO(document.tobytes()), "report.pdf")},
    )
    document.close()

    assert response.status_code == 200
    with ZipFile(BytesIO(response.data)) as workbook:
        worksheet_xml = workbook.read("xl/worksheets/sheet1.xml")
        assert b"Quarterly revenue" in worksheet_xml


def test_pdf_to_excel_extracts_detected_tables_into_columns():
    document = fitz.open()
    page = document.new_page()
    xs = [50, 180, 300]
    ys = [50, 90, 130]
    for x in xs:
        page.draw_line((x, ys[0]), (x, ys[-1]))
    for y in ys:
        page.draw_line((xs[0], y), (xs[-1], y))
    page.insert_text((60, 75), "Name")
    page.insert_text((190, 75), "Score")
    page.insert_text((60, 115), "Ada")
    page.insert_text((190, 115), "95")
    response = app.test_client().post(
        "/convert?format=.xlsx",
        data={"file": (BytesIO(document.tobytes()), "table.pdf")},
    )
    document.close()

    assert response.status_code == 200
    with ZipFile(BytesIO(response.data)) as workbook:
        worksheet_xml = workbook.read("xl/worksheets/sheet1.xml")
        assert b"Name" in worksheet_xml
        assert b"Score" in worksheet_xml
        assert b'r="C1"' in worksheet_xml


def test_pdf_to_excel_uses_ocr_for_scanned_pages(monkeypatch):
    from opticonverterbackend.converters import pdf_converter

    image = Image.new("RGB", (400, 200), "white")
    ImageDraw.Draw(image).text((20, 20), "Name       Score", fill="black")
    image_bytes = BytesIO()
    image.save(image_bytes, format="PNG")
    document = fitz.open()
    page = document.new_page()
    page.insert_image(page.rect, stream=image_bytes.getvalue())

    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t10\t10\t40\t12\t90\tName\n"
        "5\t1\t1\t1\t1\t2\t140\t10\t48\t12\t90\tScore\n"
    )
    monkeypatch.setattr(pdf_converter, "tool", lambda name: name)
    monkeypatch.setattr(
        pdf_converter,
        "run",
        lambda command, **_kwargs: SimpleNamespace(stdout=tsv.encode()),
    )

    response = app.test_client().post(
        "/ai-convert?format=.xlsx",
        data={"file": (BytesIO(document.tobytes()), "scanned.pdf")},
    )
    document.close()

    assert response.status_code == 200
    with ZipFile(BytesIO(response.data)) as workbook:
        worksheet_xml = workbook.read("xl/worksheets/sheet1.xml")
        assert b"Name" in worksheet_xml
        assert b"Score" in worksheet_xml


def test_scanned_pdf_page_raster_size_is_bounded():
    from opticonverterbackend.converters.common import ConversionFailure
    from opticonverterbackend.converters.pdf_converter import _check_page_raster_size

    page = SimpleNamespace(rect=SimpleNamespace(width=10_000, height=10_000))

    with pytest.raises(ConversionFailure, match="40 megapixels"):
        _check_page_raster_size(page, 180)


def test_audio_compression_can_convert_wav_to_mp3(monkeypatch):
    from opticonverterbackend.converters import router

    def fake_audio_convert(source, output, source_ext, target, compression):
        Path(output).write_bytes(b"compressed audio")

    monkeypatch.setattr(router, "audio_convert", fake_audio_convert)
    response = app.test_client().post(
        "/convert?format=.mp3&compress=any&compression=50",
        data={"file": (BytesIO(b"fake wav input"), "audio.wav")},
    )

    assert response.status_code == 200
    assert response.data == b"compressed audio"


def test_batch_and_pdf_merge_endpoints_enforce_ten_file_limit():
    files = [(BytesIO(b"unused"), f"file-{index}.pdf") for index in range(11)]
    client = app.test_client()

    batch = client.post("/ai/convert?format=.pdf", data={"files": files})
    merge = client.post(
        "/pdf/merge",
        data={"files": [(BytesIO(b"unused"), f"file-{index}.pdf") for index in range(11)]},
    )

    assert batch.status_code == 422
    assert "no more than 10" in batch.get_json()["detail"]
    assert merge.status_code == 422
    assert "no more than 10" in merge.get_json()["detail"]


def test_ai_chat_asks_for_a_file_and_keeps_requested_format():
    client = app.test_client()
    response = client.post(
        "/ai/chat",
        json={"message": "Convert it to Word"},
    )
    follow_up = client.post(
        "/ai/chat",
        json={
            "message": "Go ahead",
            "filename": "report.pdf",
            "previous_format": response.get_json()["format"],
        },
    )

    assert response.status_code == 200
    assert response.get_json()["action"] == "needs_file"
    assert response.get_json()["format"] == ".docx"
    assert follow_up.get_json()["action"] == "convert"
    assert follow_up.get_json()["format"] == ".docx"


def test_ai_chat_suggests_only_distinct_supported_pdf_outputs():
    response = app.test_client().post(
        "/ai/chat",
        json={"message": "Convert this PDF", "filename": "report.pdf"},
    )

    assert response.status_code == 200
    result = response.get_json()
    assert result["action"] == "choose_format"
    assert set(result["options"]) == {".docx", ".jpg", ".png", ".xlsx", ".compress"}
    assert ".pdf" not in result["options"]


def test_ai_chat_maps_jpeg_request_to_frontend_supported_jpg_output():
    response = app.test_client().post(
        "/ai/chat",
        json={"message": "Convert this to JPEG", "filename": "photo.png"},
    )

    assert response.status_code == 200
    assert response.get_json()["format"] == ".jpg"


def test_ai_chat_offers_supported_outputs_for_unsupported_pair():
    response = app.test_client().post(
        "/ai/chat",
        json={"message": "Convert this image to Word", "filename": "photo.png"},
    )

    assert response.status_code == 200
    result = response.get_json()
    assert result["action"] == "choose_format"
    assert result["format"] is None
    assert ".jpg" in result["options"]
    assert ".pdf" in result["options"]


def test_ai_chat_rejects_empty_or_oversized_messages():
    client = app.test_client()

    empty_response = client.post("/ai/chat", json={"message": " "})
    oversized_response = client.post(
        "/ai/chat",
        json={"message": "x" * 2001},
    )

    assert empty_response.status_code == 400
    assert oversized_response.status_code == 413


def test_formats_endpoint_describes_supported_operations():
    response = app.test_client().get("/formats")

    assert response.status_code == 200
    formats = response.get_json()
    assert formats["max_upload_bytes"] == 50 * 1024 * 1024
    assert formats["operations"] == ["merge", "split", "rotate", "watermark", "metadata"]
    assert formats["conversions"]["documents"]["pairs"] == {
        ".docx": [".pdf"],
        ".md": [".pdf"],
        ".pptx": [".pdf"],
        ".txt": [".pdf"],
        ".xlsx": [".csv", ".pdf", ".xls"],
        ".xls": [".csv", ".pdf", ".xlsx"],
        ".csv": [".pdf", ".xls", ".xlsx"],
    }
    assert ".md" in formats["conversions"]["documents"]["input"]
    assert ".avif" in formats["conversions"]["images"]["input"]
    assert ".avif" in formats["conversions"]["images"]["output"]
    assert ".xlsx" in formats["conversions"]["pdf"]["output"]
    assert formats["password_removal"] == {
        "input": [".docx", ".pdf", ".pptx", ".xlsx"],
        "requires_existing_password": True,
    }


def encrypted_pdf(password):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.encrypt(password)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def office_package(extension):
    main_parts = {
        ".docx": "word/document.xml",
        ".pptx": "ppt/presentation.xml",
        ".xlsx": "xl/workbook.xml",
    }
    output = BytesIO()
    with ZipFile(output, "w") as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr(main_parts[extension], "<document/>")
    return output.getvalue()


def test_password_analysis_detects_protected_and_unprotected_pdfs():
    client = app.test_client()
    protected = client.post(
        "/api/analyze-password",
        data={"file": (BytesIO(encrypted_pdf("known-password")), "locked.pdf")},
    )
    assert protected.status_code == 200
    assert protected.get_json() == {"password_protected": True}
    assert protected.headers["Cache-Control"] == "no-store"

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    unprotected = BytesIO()
    writer.write(unprotected)
    response = client.post(
        "/api/analyze-password",
        data={"file": (BytesIO(unprotected.getvalue()), "plain.pdf")},
    )
    assert response.status_code == 200
    assert response.get_json() == {"password_protected": False}


def test_password_analysis_detects_encrypted_office_document(monkeypatch):
    from opticonverterbackend.converters import document_security

    class FakeOfficeFile:
        def __init__(self, _source):
            pass

        def is_encrypted(self):
            return True

    monkeypatch.setattr(document_security.msoffcrypto, "OfficeFile", FakeOfficeFile)
    response = app.test_client().post(
        "/api/analyze-password",
        data={"file": (BytesIO(b"encrypted office"), "locked.docx")},
    )
    assert response.status_code == 200
    assert response.get_json() == {"password_protected": True}


def test_password_analysis_recognizes_unencrypted_office_package():
    response = app.test_client().post(
        "/api/analyze-password",
        data={"file": (BytesIO(office_package(".docx")), "plain.docx")},
    )
    assert response.status_code == 200
    assert response.get_json() == {"password_protected": False}


def test_password_removal_unlocks_pdf_with_current_password(monkeypatch):
    monkeypatch.setattr("opticonverterbackend.app.PASSWORD_UNLOCK_FAILURES", {})
    response = app.test_client().post(
        "/api/remove-password",
        data={
            "file": (BytesIO(encrypted_pdf("known-password")), "locked.pdf"),
            "password": "known-password",
        },
    )

    assert response.status_code == 200
    assert response.headers["Content-Disposition"].endswith("filename=locked-unlocked.pdf")
    assert response.headers["Cache-Control"] == "no-store"
    unlocked = PdfReader(BytesIO(response.data))
    assert not unlocked.is_encrypted
    assert len(unlocked.pages) == 1


def test_password_removal_rejects_wrong_password_and_rate_limits(monkeypatch):
    failures = {}
    monkeypatch.setattr("opticonverterbackend.app.PASSWORD_UNLOCK_FAILURES", failures)
    client = app.test_client()

    for _ in range(5):
        response = client.post(
            "/api/remove-password",
            data={
                "file": (BytesIO(encrypted_pdf("known-password")), "locked.pdf"),
                "password": "incorrect",
            },
        )
        assert response.status_code == 422
        assert response.get_json()["detail"] == "The password is incorrect."

    limited = client.post(
        "/api/remove-password",
        data={
            "file": (BytesIO(encrypted_pdf("known-password")), "locked.pdf"),
            "password": "known-password",
        },
    )
    assert limited.status_code == 429
    assert len(failures) == 1


def test_password_removal_rejects_unprotected_and_unsupported_documents(monkeypatch):
    monkeypatch.setattr("opticonverterbackend.app.PASSWORD_UNLOCK_FAILURES", {})
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    unprotected = BytesIO()
    writer.write(unprotected)

    response = app.test_client().post(
        "/api/remove-password",
        data={
            "file": (BytesIO(unprotected.getvalue()), "plain.pdf"),
            "password": "not-needed",
        },
    )
    assert response.status_code == 422
    assert response.get_json()["detail"] == "This PDF is not password-protected."

    response = app.test_client().post(
        "/api/remove-password",
        data={
            "file": (BytesIO(b"legacy document"), "legacy.doc"),
            "password": "known-password",
        },
    )
    assert response.status_code == 422
    assert response.get_json()["detail"] == "Supported files are PDF, DOCX, PPTX, and XLSX."


def test_password_removal_unlocks_office_document_with_current_password(monkeypatch):
    from opticonverterbackend.converters import document_security

    received = {}

    class FakeOfficeFile:
        def __init__(self, _source):
            pass

        def is_encrypted(self):
            return True

        def load_key(self, password, verify_password):
            received["password"] = password
            received["verify_password"] = verify_password

        def decrypt(self, output, verify_integrity):
            received["verify_integrity"] = verify_integrity
            output.write(b"unlocked document")

    monkeypatch.setattr(document_security.msoffcrypto, "OfficeFile", FakeOfficeFile)
    response = app.test_client().post(
        "/api/remove-password",
        data={
            "file": (BytesIO(b"encrypted document"), "locked.docx"),
            "password": "known-password",
        },
    )

    assert response.status_code == 200
    assert response.data == b"unlocked document"
    assert response.headers["Content-Disposition"].endswith("filename=locked-unlocked.docx")
    assert received == {
        "password": "known-password",
        "verify_password": True,
        "verify_integrity": True,
    }


def test_document_router_rejects_unavailable_format_pairs(tmp_path):
    from opticonverterbackend.converters.common import ConversionFailure
    from opticonverterbackend.converters.router import convert_file

    source = tmp_path / "source.docx"
    source.write_bytes(b"not inspected because this pair is rejected before conversion")

    for source_name, target in [
        ("source.docx", ".xlsx"),
        ("source.docx", ".csv"),
        ("source.pptx", ".xls"),
        ("source.txt", ".xlsx"),
        ("source.txt", ".csv"),
        ("source.md", ".xlsx"),
    ]:
        with pytest.raises(ConversionFailure):
            convert_file(source, tmp_path / f"output{target}", source_name, target)


def test_markdown_router_writes_pdf(tmp_path):
    from opticonverterbackend.converters.router import convert_file

    source = tmp_path / "source.md"
    output = tmp_path / "output.pdf"
    source.write_text("# Markdown heading\n\nA paragraph.", encoding="utf-8")

    convert_file(source, output, source.name, ".pdf")

    assert output.is_file()
    assert output.read_bytes().startswith(b"%PDF")


def test_cors_allows_configured_origin(monkeypatch):
    monkeypatch.setattr("opticonverterbackend.app.allowed_origins", {"https://opticonverter.com"})

    response = app.test_client().get(
        "/health",
        headers={"Origin": "https://opticonverter.com"},
    )

    assert response.headers["Access-Control-Allow-Origin"] == "https://opticonverter.com"


def test_cors_rejects_unconfigured_origin(monkeypatch):
    monkeypatch.setattr("opticonverterbackend.app.allowed_origins", {"https://opticonverter.com"})

    response = app.test_client().get(
        "/health",
        headers={"Origin": "https://attacker.example"},
    )

    assert "Access-Control-Allow-Origin" not in response.headers
