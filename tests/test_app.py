from io import BytesIO
from zipfile import ZipFile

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
    monkeypatch.setattr(audio_converter, "run", commands.append)
    monkeypatch.setattr(video_converter, "run", commands.append)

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
    assert set(result["options"]) == {".docx", ".jpg", ".png", ".compress"}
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
