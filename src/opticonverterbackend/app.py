import hashlib
import os
import re
import shutil
import smtplib
import ssl
import tempfile
import time
import zipfile
from email.message import EmailMessage, Message
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flask import Flask, jsonify, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from reportlab.pdfgen.canvas import Canvas

from .converters import (
    ARCHIVE_INPUTS,
    ARCHIVE_OUTPUTS,
    AUDIO_INPUTS,
    AUDIO_OUTPUTS,
    IMAGE_INPUTS,
    IMAGE_OUTPUTS,
    OFFICE_CONVERSIONS,
    OFFICE_INPUTS,
    OFFICE_OUTPUTS,
    VIDEO_INPUTS,
    VIDEO_OUTPUTS,
    ConversionFailure,
    convert_file,
    output_extension,
)
from .converters.image_converter import image_convert
from .converters.office_converter import document_to_pdf
from .converters.ocr_converter import image_ocr as extract_image_text
from .converters.pdf_converter import (
    pdf_compress,
    pdf_merge,
    pdf_pages,
    pdf_split,
    pdf_to_editable_docx,
)
from .converters.pdf_tools import (
    rotate_selected_pages,
    split_ranges,
    pdf_add_page_numbers,
    pdf_annotate,
    pdf_compare,
    pdf_crop,
    pdf_forms,
    pdf_ocr_searchable,
    pdf_organize,
    pdf_protect,
    pdf_redact,
    pdf_repair,
    pdf_sign_certificate,
    pdf_sign_visual,
    pdf_to_markdown,
    pdf_to_pdfa,
    pdf_to_pptx,
)
from .converters.document_security import (
    MAX_PASSWORD_LENGTH,
    PasswordRemovalError,
    SUPPORTED_EXTENSIONS as PASSWORD_REMOVAL_EXTENSIONS,
    is_password_protected,
    remove_open_password,
)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_OUTPUT_BYTES = 100 * 1024 * 1024
MAX_BATCH_FILES = 10
MAX_OCR_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_OCR_PIXELS = 40_000_000
MAX_FEEDBACK_LENGTH = 5_000
MAX_AI_CHAT_MESSAGE_LENGTH = 2_000
PASSWORD_UNLOCK_FAILURE_LIMIT = 5
PASSWORD_UNLOCK_FAILURE_WINDOW_SECONDS = 3600
FEEDBACK_TOPICS = {
    "General feedback",
    "Report a problem",
    "Suggest a converter",
    "Accessibility feedback",
}
FEEDBACK_RATE_LIMIT = {}
PASSWORD_UNLOCK_FAILURES = {}
PASSWORD_UNLOCK_FAILURES_LOCK = Lock()
FILE_IMPORT_REQUESTS = {}
FILE_IMPORT_REQUESTS_LOCK = Lock()
FILE_IMPORT_RATE_LIMIT = 20
FILE_IMPORT_RATE_WINDOW_SECONDS = 3600

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
allowed_origins = {
    origin.strip()
    for origin in os.environ.get("FRONTEND_ORIGIN", "http://localhost:5173").split(",")
    if origin.strip()
}


@app.after_request
def add_cors_headers(response):
    if request.endpoint == "formats":
        response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=60"
    else:
        response.headers["Cache-Control"] = "no-store"
    origin = request.headers.get("Origin")
    if origin in allowed_origins:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        response.headers["Vary"] = "Origin"
    return response


def fail(message, status=400):
    return jsonify(detail=message), status


def ai_chat_supported_targets(input_extension):
    if input_extension == ".pdf":
        targets = {".jpg", ".png", ".docx", ".xlsx"}
    elif input_extension in IMAGE_INPUTS:
        targets = (IMAGE_OUTPUTS - {".jpeg"}) | {".pdf", ".resize"}
    elif input_extension in OFFICE_INPUTS:
        targets = OFFICE_CONVERSIONS.get(input_extension, set())
    elif input_extension in {".txt", ".md"}:
        targets = {".pdf"}
    elif input_extension in VIDEO_INPUTS:
        targets = VIDEO_OUTPUTS | {".mp3", ".gif"}
    elif input_extension in AUDIO_INPUTS:
        targets = AUDIO_OUTPUTS
    elif input_extension in ARCHIVE_INPUTS:
        targets = ARCHIVE_OUTPUTS
    else:
        return set()

    compressible = {
        ".pdf",
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".avif",
        ".docx",
        ".pptx",
        ".xlsx",
        ".mp3",
        ".aac",
        ".m4a",
        ".wav",
        ".flac",
        ".ogg",
        ".opus",
        ".mp4",
        ".mov",
        ".mkv",
        ".webm",
        ".avi",
        ".m4v",
        ".zip",
        ".tar",
        ".tar.gz",
        ".tgz",
    }
    if input_extension in compressible:
        targets = set(targets) | {".compress"}
    return set(targets)


def ai_chat_requested_target(message):
    normalized = message.lower()
    if re.search(r"\b(compress|compression|smaller|shrink|reduce\s+(?:the\s+)?size)\b", normalized):
        return ".compress"
    if re.search(r"\b(resize|crop|dimensions|resolution)\b", normalized):
        return ".resize"

    aliases = {
        ".tar.gz": ("tar.gz", "tgz", "gzip tar"),
        ".avif": ("avif",),
        ".docx": ("docx", "word", "word document"),
        ".xlsx": ("xlsx", "excel", "spreadsheet"),
        ".jpg": ("jpg", "jpeg"),
        ".png": ("png",),
        ".webp": ("webp",),
        ".pdf": ("pdf",),
        ".pptx": ("pptx", "powerpoint", "presentation"),
        ".xls": ("xls",),
        ".csv": ("csv",),
        ".mp3": ("mp3",),
        ".m4a": ("m4a",),
        ".wav": ("wav",),
        ".aac": ("aac",),
        ".flac": ("flac",),
        ".ogg": ("ogg", "opus"),
        ".mp4": ("mp4",),
        ".mov": ("mov", "quicktime"),
        ".mkv": ("mkv",),
        ".webm": ("webm",),
        ".gif": ("gif",),
        ".zip": ("zip",),
        ".tar": ("tar",),
    }
    destination = re.search(
        r"\b(?:to|into|as)\s+(?:(?:a|an|the)\s+)?([^,.!?;]+)",
        normalized,
    )
    if not destination:
        return None

    requested = destination.group(1).strip().lstrip(".")
    for extension, names in sorted(
        aliases.items(), key=lambda item: max(map(len, item[1])), reverse=True
    ):
        if any(
            re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", requested) for name in names
        ):
            return extension
    return None


def resolve_ai_chat(message, filename="", previous_format=""):
    target = ai_chat_requested_target(message)
    if target is None and previous_format in {".compress", ".resize"} | set(
        IMAGE_OUTPUTS
    ) | OFFICE_OUTPUTS | VIDEO_OUTPUTS | AUDIO_OUTPUTS | ARCHIVE_OUTPUTS | {
        ".pdf",
        ".docx",
        ".gif",
    }:
        target = previous_format

    if not filename:
        if target:
            target_name = (
                "a smaller file"
                if target == ".compress"
                else "a resized image"
                if target == ".resize"
                else target.lstrip(".").upper()
            )
            return {
                "action": "needs_file",
                "format": target,
                "compress": target == ".compress",
                "message": f"Got it. Attach the file you want converted to {target_name}.",
                "options": [],
            }
        return {
            "action": "needs_file",
            "format": None,
            "compress": False,
            "message": "Attach a file and tell me what format you want, for example “convert this PDF to Word.”",
            "options": [],
        }

    filename = Path(filename.replace("\\", "/")).name
    lower_name = filename.lower()
    input_extension = ".tar.gz" if lower_name.endswith(".tar.gz") else Path(lower_name).suffix
    supported_targets = ai_chat_supported_targets(input_extension)
    if not supported_targets:
        return {
            "action": "unsupported_file",
            "format": None,
            "compress": False,
            "message": "I can only help convert file types supported by OptiConverter. Try a supported document, image, audio, video, or archive file.",
            "options": [],
        }

    if target is None or target not in supported_targets:
        options = sorted(supported_targets - {".compress"})
        if ".compress" in supported_targets:
            options.append(".compress")
        option_names = [
            "a smaller file" if option == ".compress" else option.lstrip(".").upper()
            for option in options
        ]
        message_text = (
            f"I can convert {filename} to {', '.join(option_names[:-1])} or {option_names[-1]}. Which output do you want?"
            if target is None and option_names
            else f"{input_extension.lstrip('.').upper()} to {target.lstrip('.').upper()} is not supported. Choose one of: {', '.join(option_names)}."
        )
        return {
            "action": "choose_format",
            "format": None,
            "compress": False,
            "message": message_text,
            "options": options,
        }

    target_name = (
        "a smaller file"
        if target == ".compress"
        else "a resized image"
        if target == ".resize"
        else target.lstrip(".").upper()
    )
    return {
        "action": "convert",
        "input_extension": input_extension,
        "format": target,
        "compress": target == ".compress",
        "message": f"I’ll convert {filename} to {target_name}. Review the conversion settings, then choose Convert when you’re ready.",
        "options": [],
    }


def feedback_rate_limited(client_ip):
    now = time.time()
    recent = [sent_at for sent_at in FEEDBACK_RATE_LIMIT.get(client_ip, []) if now - sent_at < 3600]
    if len(recent) >= 5:
        FEEDBACK_RATE_LIMIT[client_ip] = recent
        return True
    recent.append(now)
    FEEDBACK_RATE_LIMIT[client_ip] = recent
    return False


def password_unlock_rate_limited(document_fingerprint):
    now = time.time()
    with PASSWORD_UNLOCK_FAILURES_LOCK:
        recent = [
            failed_at
            for failed_at in PASSWORD_UNLOCK_FAILURES.get(document_fingerprint, [])
            if now - failed_at < PASSWORD_UNLOCK_FAILURE_WINDOW_SECONDS
        ]
        if recent:
            PASSWORD_UNLOCK_FAILURES[document_fingerprint] = recent
        else:
            PASSWORD_UNLOCK_FAILURES.pop(document_fingerprint, None)
        return len(recent) >= PASSWORD_UNLOCK_FAILURE_LIMIT


def record_password_unlock_failure(document_fingerprint):
    now = time.time()
    with PASSWORD_UNLOCK_FAILURES_LOCK:
        recent = [
            failed_at
            for failed_at in PASSWORD_UNLOCK_FAILURES.get(document_fingerprint, [])
            if now - failed_at < PASSWORD_UNLOCK_FAILURE_WINDOW_SECONDS
        ]
        recent.append(now)
        PASSWORD_UNLOCK_FAILURES[document_fingerprint] = recent


def send_feedback_email(topic, name, reply_email, message, page):
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_username = os.environ.get("SMTP_USERNAME", "")
    smtp_password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("FEEDBACK_FROM_EMAIL", smtp_username)
    recipient = os.environ.get("FEEDBACK_TO_EMAIL", "support@opticonverter.com")
    if not smtp_username or not smtp_password or not sender:
        raise RuntimeError(
            "Feedback email delivery is not configured. Email support@opticonverter.com directly."
        )

    email_message = EmailMessage()
    email_message["Subject"] = f"OptiConverter feedback: {topic}"
    email_message["From"] = sender
    email_message["To"] = recipient
    if reply_email:
        email_message["Reply-To"] = reply_email
    email_message.set_content(
        "OptiConverter feedback received\n\n"
        f"Topic: {topic}\n"
        f"Name: {name or 'Not provided'}\n"
        f"Reply email: {reply_email or 'Not provided'}\n"
        f"Page: {page or 'Not provided'}\n\n"
        f"Message:\n{message}\n"
    )

    with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as smtp:
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())
        smtp.ehlo()
        smtp.login(smtp_username, smtp_password)
        smtp.send_message(email_message)


def checked_upload(field="file"):
    uploaded = request.files.get(field)
    if not uploaded or not uploaded.filename:
        raise ValueError("Upload a PDF in the file field.")
    suffix = Path(uploaded.filename).suffix.lower()
    if suffix != ".pdf":
        raise ValueError("Only PDF files are supported.")
    directory = tempfile.mkdtemp(prefix="opticonverter-")
    source = Path(directory) / "input.pdf"
    uploaded.save(source)
    if source.stat().st_size == 0:
        shutil.rmtree(directory, ignore_errors=True)
        raise ValueError("The uploaded file is empty.")
    return directory, source, Path(uploaded.filename).stem


def checked_output(path):
    if not path.exists() or path.stat().st_size == 0:
        raise ValueError("The conversion did not produce an output file.")
    if path.stat().st_size > MAX_OUTPUT_BYTES:
        raise ValueError("The converted file is larger than the 100 MB output limit.")


def safe_stem(filename, fallback):
    stem = Path(filename).stem.strip()
    return stem or fallback


def normalize_to_pdf(uploaded, directory, index):
    filename = uploaded.filename or ""
    suffix = Path(filename).suffix.lower()
    supported = {".pdf", ".docx", ".png", ".jpg", ".jpeg", ".txt", ".md"}
    if suffix not in supported:
        raise ValueError("Supported input files are PDF, DOCX, PNG, JPG, TXT, and Markdown.")
    source = Path(directory) / f"input-{index}{suffix}"
    uploaded.save(source)
    if source.stat().st_size == 0:
        raise ValueError(f"{filename} is empty.")
    normalized = Path(directory) / f"normalized-{index}.pdf"
    if suffix == ".pdf":
        shutil.copyfile(source, normalized)
    elif suffix == ".docx":
        document_to_pdf(source, normalized, directory)
    elif suffix in {".png", ".jpg", ".jpeg"}:
        image_convert(source, normalized, ".pdf", quality=85)
    else:
        document_to_pdf(source, normalized, directory)
    checked_output(normalized)
    return normalized, safe_stem(filename, f"document-{index}")


def batch_output(source, output, target):
    if target in (".jpg", ".png"):
        pdf_pages(source, output, target, source.stem)
    elif target == ".docx":
        pdf_to_editable_docx(source, output, output.parent)
    elif target == ".pdf":
        pdf_compress(source, output)
    else:
        raise ValueError("Choose .jpg, .png, .docx, or .pdf.")


def send_result(directory, output, download_name):
    checked_output(output)
    response = send_file(output, as_attachment=True, download_name=download_name)

    @response.call_on_close
    def cleanup():
        shutil.rmtree(directory, ignore_errors=True)

    return response


@app.get("/health")
def health():
    return jsonify(status="ok")


class ProviderRedirectHandler(HTTPRedirectHandler):
    def __init__(self, provider):
        super().__init__()
        self.provider = provider

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_allowed_provider_url(newurl, self.provider):
            raise ValueError("The file provider redirected to an unsupported download host.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_allowed_provider_url(url, provider):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port:
        return False
    if provider == "google-drive":
        return host in {"drive.google.com", "drive.usercontent.google.com"} or host.endswith(
            ".googleusercontent.com"
        )
    if provider == "dropbox":
        return (
            host == "dropbox.com"
            or host.endswith(".dropbox.com")
            or host.endswith(".dropboxusercontent.com")
        )
    return False


def _normalize_provider_share_url(provider, url):
    if not isinstance(url, str) or len(url) > 2_000:
        raise ValueError("Paste a valid shared file link.")
    parsed = urlparse(url.strip())
    if not _is_allowed_provider_url(url.strip(), provider):
        raise ValueError("Use an HTTPS shared link from the selected provider.")

    if provider == "google-drive":
        query = parse_qs(parsed.query)
        match = re.search(r"/(?:file/d|uc)/([A-Za-z0-9_-]{10,})", parsed.path)
        file_id = (match.group(1) if match else "") or (query.get("id") or [""])[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,}", file_id):
            raise ValueError("Use a Google Drive file link, not a folder or document link.")
        return "https://drive.google.com/uc?" + urlencode({"export": "download", "id": file_id})

    if provider == "dropbox":
        if not (parsed.path.startswith("/s/") or parsed.path.startswith("/scl/fi/")):
            raise ValueError("Use a Dropbox shared-file link, not a folder link.")
        query = parse_qs(parsed.query, keep_blank_values=True)
        query["dl"] = ["1"]
        return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))

    raise ValueError("Choose Google Drive or Dropbox.")


def _allow_file_import_request(client_ip):
    now = time.time()
    with FILE_IMPORT_REQUESTS_LOCK:
        recent = [
            timestamp
            for timestamp in FILE_IMPORT_REQUESTS.get(client_ip, [])
            if now - timestamp < FILE_IMPORT_RATE_WINDOW_SECONDS
        ]
        if len(recent) >= FILE_IMPORT_RATE_LIMIT:
            FILE_IMPORT_REQUESTS[client_ip] = recent
            return False
        recent.append(now)
        FILE_IMPORT_REQUESTS[client_ip] = recent
        return True


@app.post("/api/import-file")
def import_shared_file():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return fail("Send a provider and shared file link.")
    provider = payload.get("provider")
    if not isinstance(provider, str) or provider not in {"google-drive", "dropbox"}:
        return fail("Choose Google Drive or Dropbox.")
    if not _allow_file_import_request(request.remote_addr or "unknown"):
        return fail("Too many cloud imports. Try again later.", 429)

    try:
        shared_url = _normalize_provider_share_url(provider, payload.get("url"))
        opener = build_opener(ProviderRedirectHandler(provider))
        file_request = Request(
            shared_url,
            headers={
                "Accept": "*/*",
                "User-Agent": "Mozilla/5.0 (compatible; OptiConverter/1.0)",
            },
        )
        with opener.open(file_request, timeout=25) as remote_file:
            content_type = remote_file.headers.get_content_type()
            content_length = remote_file.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_UPLOAD_BYTES:
                return fail("The shared file is over the 50 MB upload limit.", 413)
            if content_type in {"text/html", "application/json", "text/xml"}:
                return fail(
                    "This shared link did not return a file. Check its sharing permissions."
                )
            file_bytes = remote_file.read(MAX_UPLOAD_BYTES + 1)
            disposition = Message()
            disposition["content-disposition"] = remote_file.headers.get("Content-Disposition", "")
            filename = disposition.get_filename()
            if not filename:
                filename = Path(urlparse(remote_file.geturl()).path).name

        if len(file_bytes) > MAX_UPLOAD_BYTES:
            return fail("The shared file is over the 50 MB upload limit.", 413)
        filename = secure_filename(filename or "")
        supported_extensions = (
            IMAGE_INPUTS
            | OFFICE_INPUTS
            | VIDEO_INPUTS
            | AUDIO_INPUTS
            | ARCHIVE_INPUTS
            | {".pdf", ".txt", ".md"}
        )
        extension = (
            ".tar.gz" if filename.lower().endswith(".tar.gz") else Path(filename).suffix.lower()
        )
        if not filename or extension not in supported_extensions:
            return fail("The shared file name must include a supported file extension.")
        if not file_bytes:
            return fail("The shared file is empty.")

        directory = tempfile.mkdtemp(prefix="opticonverter-cloud-import-")
        source = Path(directory) / filename
        source.write_bytes(file_bytes)
        return send_result(directory, source, filename)
    except HTTPError as error:
        if error.code in {401, 403, 404}:
            return fail(
                "Could not access this file. Enable access for anyone with the shared link."
            )
        return fail("The cloud provider could not download this file right now.", 502)
    except (HTTPException, TimeoutError, URLError, ValueError) as error:
        message = (
            str(error)
            if isinstance(error, ValueError)
            else "The cloud provider could not download this file right now."
        )
        return fail(message or "The shared file could not be imported.", 400)


@app.post("/ai/chat")
def ai_chat():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return fail("Send a JSON object with a message.", 400)

    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        return fail("Enter what you want to do with your file.", 400)
    message = message.strip()
    if len(message) > MAX_AI_CHAT_MESSAGE_LENGTH:
        return fail(f"Messages must be {MAX_AI_CHAT_MESSAGE_LENGTH} characters or fewer.", 413)

    filename = payload.get("filename", "")
    if not isinstance(filename, str) or len(filename) > 255:
        return fail("File name must be 255 characters or fewer.", 400)
    previous_format = payload.get("previous_format", "")
    if not isinstance(previous_format, str) or len(previous_format) > 20:
        return fail("The previous output format is invalid.", 400)

    return jsonify(resolve_ai_chat(message, filename, previous_format))


@app.get("/formats")
def formats():
    document_inputs = sorted(OFFICE_INPUTS | {".md", ".txt"})
    ai_inputs = sorted(
        {".pdf", ".txt", ".md"}
        | IMAGE_INPUTS
        | OFFICE_INPUTS
        | VIDEO_INPUTS
        | AUDIO_INPUTS
        | ARCHIVE_INPUTS
    )
    ai_outputs = sorted(
        IMAGE_OUTPUTS
        | OFFICE_OUTPUTS
        | VIDEO_OUTPUTS
        | AUDIO_OUTPUTS
        | ARCHIVE_OUTPUTS
        | {".pdf", ".gif", ".docx"}
    )
    return jsonify(
        {
            "max_upload_bytes": MAX_UPLOAD_BYTES,
            "native_tools": {
                "ffmpeg": bool(shutil.which("ffmpeg")),
                "ghostscript": bool(shutil.which("gs")),
                "gs": bool(shutil.which("gs")),
                "libreoffice": bool(shutil.which("libreoffice")),
                "pdftoppm": bool(shutil.which("pdftoppm")),
                "poppler": bool(shutil.which("pdftoppm")),
                "tesseract": bool(shutil.which("tesseract")),
                "tesseract.js": False,
            },
            "ocr_engine": "tesseract",
            "ocr_endpoint_configured": bool(shutil.which("tesseract")),
            "password_removal": {
                "input": sorted(PASSWORD_REMOVAL_EXTENSIONS),
                "requires_existing_password": True,
            },
            "conversions": {
                "images": {
                    "input": sorted(IMAGE_INPUTS),
                    "output": sorted(IMAGE_OUTPUTS | {".pdf"}),
                    "processing": "Python Pillow and pillow-heif",
                },
                "pdf": {
                    "input": [".pdf"],
                    "output": [".jpg", ".jpeg", ".png", ".pdf", ".docx", ".xlsx"],
                    "processing": "Poppler, Ghostscript, PyMuPDF, and Tesseract",
                },
                "documents": {
                    "input": document_inputs,
                    "output": sorted(OFFICE_OUTPUTS),
                    "pairs": {
                        source: sorted(targets) for source, targets in OFFICE_CONVERSIONS.items()
                    }
                    | {".md": [".pdf"], ".txt": [".pdf"]},
                    "processing": "LibreOffice and the text renderer",
                },
                "video": {
                    "input": sorted(VIDEO_INPUTS),
                    "output": sorted(VIDEO_OUTPUTS | AUDIO_OUTPUTS | {".gif"}),
                    "processing": "FFmpeg",
                },
                "audio": {
                    "input": sorted(AUDIO_INPUTS),
                    "output": sorted(AUDIO_OUTPUTS),
                    "processing": "FFmpeg",
                },
                "archives": {
                    "input": sorted(ARCHIVE_INPUTS),
                    "output": sorted(ARCHIVE_OUTPUTS),
                    "processing": "Python zipfile and tarfile",
                },
            },
            "pdf": [".jpg", ".png", ".docx", ".pdf", ".xlsx"],
            "ai": {
                "endpoint": "/ai-convert",
                "input": ai_inputs,
                "output": ai_outputs,
            },
            "operations": ["merge", "split", "rotate", "watermark", "metadata"],
        }
    )


@app.errorhandler(RequestEntityTooLarge)
def request_too_large(_error):
    return fail("Files must be 50 MB or smaller.", 413)


@app.post("/api/feedback")
def feedback():
    payload = request.get_json(silent=True) or {}
    topic = str(payload.get("topic", "")).strip()
    name = str(payload.get("name", "")).strip()
    reply_email = str(payload.get("email", "")).strip()
    message = str(payload.get("message", "")).strip()
    page = str(payload.get("page", "")).strip()

    if topic not in FEEDBACK_TOPICS:
        return fail("Choose a valid feedback type.")
    if not message or len(message) > MAX_FEEDBACK_LENGTH:
        return fail(f"Feedback must be between 1 and {MAX_FEEDBACK_LENGTH} characters.")
    if len(name) > 120 or any(ord(character) < 32 for character in name):
        return fail("Name must be 120 characters or fewer.")
    if len(reply_email) > 254 or (
        reply_email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", reply_email)
    ):
        return fail("Enter a valid reply email address.")
    parsed_page = urlparse(page)
    if len(page) > 2048 or (page and parsed_page.scheme not in {"http", "https"}):
        return fail("Page URL must be a valid HTTP or HTTPS URL.")

    if not os.environ.get("SMTP_USERNAME") or not os.environ.get("SMTP_PASSWORD"):
        return fail(
            "Feedback email delivery is not configured. Email support@opticonverter.com directly.",
            503,
        )
    if feedback_rate_limited(request.remote_addr or "unknown"):
        return fail("Too many feedback messages. Please try again later.", 429)
    try:
        send_feedback_email(topic, name, reply_email, message, page)
    except RuntimeError as error:
        return fail(str(error), 503)
    except (smtplib.SMTPException, OSError, ValueError):
        app.logger.exception("Feedback email delivery failed")
        return fail(
            "We could not deliver your feedback right now. Please email support@opticonverter.com directly.",
            502,
        )

    return jsonify(message="Feedback sent successfully."), 200


@app.post("/convert")
@app.post("/ai-convert")
def ai_mode_convert():
    directory = None
    try:
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename:
            raise ValueError("Upload one file in the file field.")
        input_name = Path(uploaded.filename).name
        lower_name = input_name.lower()
        input_ext = ".tar.gz" if lower_name.endswith(".tar.gz") else Path(lower_name).suffix
        target = request.args.get("format", "").lower()
        if not input_ext or not target:
            raise ValueError("Choose an input file and an output format from the dropdown.")

        quality = request.args.get("quality", "85")
        if not quality.isdigit() or not 30 <= int(quality) <= 100:
            raise ValueError("Image quality must be an integer between 30 and 100.")
        compression_value = request.args.get("compression", "auto").lower()
        compression = None if compression_value == "auto" else int(compression_value)
        if compression is not None and not 0 <= compression <= 90:
            raise ValueError("Compression must be an integer between 0 and 90 percent.")
        compress = request.args.get("compress", "").lower() == "any"
        resize = None
        if request.args.get("resize", "").lower() == "any":
            width_value = request.args.get("width", "1200")
            height_value = request.args.get("height", "1200")
            resize_mode = request.args.get("resize_mode", "fit").lower()
            if not width_value.isdigit() or not height_value.isdigit():
                raise ValueError("Image width and height must be whole numbers.")
            width, height = int(width_value), int(height_value)
            if not 1 <= width <= 8192 or not 1 <= height <= 8192 or width * height > 40_000_000:
                raise ValueError(
                    "Image dimensions must be at most 8192 pixels per side and 40 megapixels total."
                )
            if resize_mode not in {"fit", "crop"}:
                raise ValueError("Resize mode must be fit or crop.")
            if input_ext not in IMAGE_INPUTS:
                raise ValueError("Image resizing is only available for supported image files.")
            resize = (width, height, resize_mode)

        directory = tempfile.mkdtemp(prefix="opticonverter-ai-")
        source = Path(directory) / f"source{input_ext}"
        uploaded.save(source)
        if source.stat().st_size == 0:
            raise ValueError("The uploaded file is empty.")
        output_ext = output_extension(input_ext, target)
        stem = input_name[:-7] if lower_name.endswith(".tar.gz") else Path(input_name).stem
        prefix = (
            f"{stem}-compressed" if compress or (input_ext == ".pdf" and target == ".pdf") else stem
        )
        output = Path(directory) / f"{safe_stem(prefix, 'converted')}{output_ext}"
        convert_file(
            source, output, input_name, target, int(quality), compression, compress, resize
        )
        checked_output(output)
        return send_result(directory, output, output.name)
    except (ValueError, RuntimeError, OSError, ConversionFailure) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/api/analyze-password")
def analyze_document_password():
    directory = None
    try:
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename:
            raise ValueError("Upload a document to check for password protection.")
        filename = Path(uploaded.filename.replace("\\", "/")).name
        extension = Path(filename).suffix.lower()
        if extension not in PASSWORD_REMOVAL_EXTENSIONS:
            raise ValueError("Supported files are PDF, DOCX, PPTX, and XLSX.")

        directory = tempfile.mkdtemp(prefix="opticonverter-password-check-")
        source = Path(directory) / f"source{extension}"
        uploaded.save(source)
        if source.stat().st_size == 0:
            raise ValueError("The uploaded file is empty.")

        response = jsonify(password_protected=is_password_protected(source, extension))
        response.headers["Cache-Control"] = "no-store"
        return response
    except (ValueError, RuntimeError, OSError, PdfReadError) as exc:
        return fail(str(exc), 422)
    finally:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)


@app.post("/api/remove-password")
def remove_document_password():
    directory = None
    try:
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename:
            raise ValueError("Upload a password-protected document.")
        filename = Path(uploaded.filename.replace("\\", "/")).name
        extension = Path(filename).suffix.lower()
        if extension not in PASSWORD_REMOVAL_EXTENSIONS:
            raise ValueError("Supported files are PDF, DOCX, PPTX, and XLSX.")
        password = request.form.get("password", "")
        if not password:
            raise ValueError("Please enter the document's current password.")
        if len(password) > MAX_PASSWORD_LENGTH:
            raise ValueError(f"Passwords must be {MAX_PASSWORD_LENGTH} characters or fewer.")

        directory = tempfile.mkdtemp(prefix="opticonverter-unlock-")
        source = Path(directory) / f"source{extension}"
        output = Path(directory) / f"unlocked{extension}"
        uploaded.save(source)
        if source.stat().st_size == 0:
            raise ValueError("The uploaded file is empty.")
        with source.open("rb") as source_file:
            fingerprint = hashlib.file_digest(source_file, "sha256").hexdigest()
        if password_unlock_rate_limited(fingerprint):
            shutil.rmtree(directory, ignore_errors=True)
            directory = None
            return fail("Too many incorrect password attempts for this file. Try again later.", 429)
        try:
            remove_open_password(source, output, extension, password)
        except PasswordRemovalError:
            record_password_unlock_failure(fingerprint)
            raise

        checked_output(output)
        download_name = f"{safe_stem(filename, 'document')}-unlocked{extension}"
        response = send_result(directory, output, download_name)
        response.headers["Cache-Control"] = "no-store"
        return response
    except PasswordRemovalError as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)
    except (ValueError, RuntimeError, OSError, PdfReadError) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/api/ocr")
def image_ocr():
    directory = None
    try:
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename:
            raise ValueError("Upload a PNG, JPG, WebP, BMP, or TIFF image.")
        extension = Path(uploaded.filename).suffix.lower()
        if extension not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}:
            return fail("Upload a PNG, JPG, WebP, BMP, or TIFF image.", 415)
        directory = tempfile.mkdtemp(prefix="opticonverter-ocr-")
        source = Path(directory) / "upload"
        uploaded.save(source)
        if source.stat().st_size > MAX_OCR_UPLOAD_BYTES:
            raise ValueError("OCR images must be 10 MB or smaller.")
        text = extract_image_text(source, directory, MAX_OCR_PIXELS)
        return jsonify(text=text, confidence=None)
    except (ValueError, RuntimeError, OSError) as exc:
        return fail(str(exc), 422)
    finally:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)


@app.post("/ai/convert")
@app.post("/convert/batch")
def ai_convert():
    directory = tempfile.mkdtemp(prefix="opticonverter-ai-")
    try:
        files = [
            uploaded
            for uploaded in request.files.getlist("files")
            if uploaded and uploaded.filename
        ]
        if not files:
            raise ValueError("Upload one or more documents in the files field.")
        if len(files) > MAX_BATCH_FILES:
            raise ValueError(f"Upload no more than {MAX_BATCH_FILES} documents at once.")
        target = request.args.get("format", "").lower()
        if target not in {".jpg", ".png", ".docx", ".pdf"}:
            raise ValueError("Choose .jpg, .png, .docx, or .pdf.")

        archive_path = Path(directory) / "converted-documents.zip"
        used_names = set()
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for index, uploaded in enumerate(files, 1):
                source, stem = normalize_to_pdf(uploaded, directory, index)
                output_suffix = ".zip" if target in {".jpg", ".png"} else target
                output = Path(directory) / f"output-{index}{output_suffix}"
                batch_output(source, output, target)
                checked_output(output)
                name = f"{stem}{output_suffix}"
                if name in used_names:
                    name = f"{stem}-{index}{output_suffix}"
                used_names.add(name)
                archive.write(output, name)
        return send_result(directory, archive_path, "converted-documents.zip")
    except (ValueError, RuntimeError, OSError, PdfReadError) as exc:
        shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/pdf/merge")
def merge():
    directory = tempfile.mkdtemp(prefix="opticonverter-")
    try:
        files = [
            uploaded
            for uploaded in request.files.getlist("files")
            if uploaded and uploaded.filename
        ]
        if len(files) < 2:
            raise ValueError("Upload at least two PDF files in the files field.")
        if len(files) > MAX_BATCH_FILES:
            raise ValueError(f"Upload no more than {MAX_BATCH_FILES} PDF files at once.")
        sources = []
        for index, uploaded in enumerate(files, 1):
            if not uploaded.filename.lower().endswith(".pdf"):
                raise ValueError("Only PDF files are supported.")
            source = Path(directory) / f"input-{index}.pdf"
            uploaded.save(source)
            if not source.stat().st_size:
                raise ValueError(f"{uploaded.filename} is empty.")
            sources.append(source)
        output = Path(directory) / "merged.pdf"
        pdf_merge(sources, output)
        checked_output(output)
        return send_result(directory, output, "merged.pdf")
    except (ValueError, RuntimeError, OSError, PdfReadError, ConversionFailure) as exc:
        shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/pdf/split")
def split():
    directory = source = None
    try:
        directory, source, stem = checked_upload()
        try:
            start = int(request.form.get("start", "1"))
            end_value = request.form.get("end", "")
            end = int(end_value) if end_value else len(PdfReader(str(source)).pages)
        except (TypeError, ValueError) as exc:
            raise ValueError("Start and end must be whole page numbers.") from exc
        output = Path(directory) / f"{stem}-pages-{start}-{end}.pdf"
        pdf_split(source, output, start, end)
        checked_output(output)
        return send_result(directory, output, output.name)
    except (ValueError, RuntimeError, OSError, PdfReadError, ConversionFailure) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/pdf/rotate")
def rotate():
    directory = source = None
    try:
        directory, source, stem = checked_upload()
        degrees = int(request.form.get("degrees", "90"))
        if degrees % 90:
            raise ValueError("Rotation must be a multiple of 90 degrees.")
        reader, writer = PdfReader(str(source)), PdfWriter()
        for page in reader.pages:
            writer.add_page(page.rotate(degrees))
        output = Path(directory) / f"{stem}-rotated.pdf"
        with output.open("wb") as stream:
            writer.write(stream)
        return send_result(directory, output, output.name)
    except (ValueError, RuntimeError) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/pdf/metadata")
def metadata():
    directory = source = None
    try:
        directory, source, stem = checked_upload()
        reader, writer = PdfReader(str(source)), PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        writer.add_metadata({f"/{key}": value for key, value in request.form.items()})
        output = Path(directory) / f"{stem}-metadata.pdf"
        with output.open("wb") as stream:
            writer.write(stream)
        return send_result(directory, output, output.name)
    except (ValueError, RuntimeError) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/pdf/watermark")
def watermark():
    directory = source = None
    try:
        directory, source, stem = checked_upload()
        text = request.form.get("text", "").strip()
        if not text:
            raise ValueError("Provide watermark text.")
        position = request.form.get("position", "diagonal")
        alignment_options = {
            "diagonal": "center",
            "center": "center",
            "header-left": "left",
            "header-center": "center",
            "header-right": "right",
            "footer-left": "left",
            "footer-center": "center",
            "footer-right": "right",
        }
        if position not in alignment_options:
            raise ValueError("Choose a valid watermark placement.")
        angle = int(request.form.get("angle", "45"))
        if angle not in {-45, 0, 45, 90}:
            raise ValueError("Choose a supported watermark direction.")
        font = request.form.get("font", "Helvetica-Bold")
        if font not in {
            "Helvetica",
            "Helvetica-Bold",
            "Times-Roman",
            "Times-Bold",
            "Courier",
            "Courier-Bold",
        }:
            raise ValueError("Choose a supported watermark font.")
        font_size = int(request.form.get("font_size", "36"))
        if not 12 <= font_size <= 72:
            raise ValueError("Watermark text size must be between 12 and 72 points.")
        opacity = int(request.form.get("opacity", "25"))
        if not 5 <= opacity <= 60:
            raise ValueError("Watermark opacity must be between 5 and 60 percent.")
        color = request.form.get("color", "#d9252a")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError("Choose a valid watermark color.")

        from reportlab.lib.colors import HexColor

        reader, writer = PdfReader(str(source)), PdfWriter()
        for page in reader.pages:
            width = float(page.mediabox.width)
            height = float(page.mediabox.height)
            overlay = Path(directory) / "watermark.pdf"
            canvas = Canvas(str(overlay), pagesize=(width, height))
            alignment = alignment_options[position]
            if position.startswith("header-"):
                x = (
                    width / 2
                    if alignment == "center"
                    else 36
                    if alignment == "left"
                    else width - 36
                )
                y = height - 36
            elif position.startswith("footer-"):
                x = (
                    width / 2
                    if alignment == "center"
                    else 36
                    if alignment == "left"
                    else width - 36
                )
                y = 36
            else:
                x, y = width / 2, height / 2
            canvas.saveState()
            canvas.setFillAlpha(opacity / 100)
            canvas.setFillColor(HexColor(color))
            canvas.setFont(font, font_size)
            canvas.translate(x, y)
            canvas.rotate(angle)
            if alignment == "left":
                canvas.drawString(0, 0, text[:200])
            elif alignment == "right":
                canvas.drawRightString(0, 0, text[:200])
            else:
                canvas.drawCentredString(0, 0, text[:200])
            canvas.restoreState()
            canvas.save()
            watermark_page = PdfReader(str(overlay)).pages[0]
            page.merge_page(watermark_page)
            writer.add_page(page)
        output = Path(directory) / f"{stem}-watermarked.pdf"
        with output.open("wb") as stream:
            writer.write(stream)
        return send_result(directory, output, output.name)
    except (ValueError, RuntimeError) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


def _process_pdf_upload(filename, processor, extension=".pdf", pass_directory=False):
    directory = None
    try:
        directory, source, stem = checked_upload()
        output = Path(directory) / f"{stem}-{filename}{extension}"
        if pass_directory:
            processor(source, output, directory)
        else:
            processor(source, output)
        checked_output(output)
        return send_result(directory, output, output.name)
    except (ValueError, RuntimeError, OSError, PdfReadError) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/pdf/split-ranges")
def split_pdf_ranges():
    return _process_pdf_upload(
        "ranges",
        lambda source, output: split_ranges(
            source,
            output,
            request.form.getlist("range"),
            request.form.get("interval"),
            MAX_OUTPUT_BYTES,
        ),
        extension=".zip",
    )


@app.post("/pdf/rotate-pages")
def rotate_pdf_pages():
    return _process_pdf_upload(
        "rotated",
        lambda source, output: rotate_selected_pages(
            source, output, request.form.getlist("rotation")
        ),
    )


@app.post("/pdf/organize")
def organize_pdf():
    return _process_pdf_upload(
        "organized",
        lambda source, output: pdf_organize(source, output, request.form.get("pages", "")),
    )


@app.post("/pdf/page-numbers")
def number_pdf_pages():
    return _process_pdf_upload(
        "numbered",
        lambda source, output: pdf_add_page_numbers(
            source,
            output,
            request.form.get("start", "1"),
            request.form.get("prefix", "").strip()[:24],
            request.form.get("position", "bottom-center"),
        ),
    )


@app.post("/pdf/protect")
def protect_pdf():
    return _process_pdf_upload(
        "protected",
        lambda source, output: pdf_protect(source, output, request.form.get("password", "")),
    )


@app.post("/pdf/crop")
def crop_pdf():
    return _process_pdf_upload(
        "cropped",
        lambda source, output: pdf_crop(
            source,
            output,
            request.form.get("top", "0"),
            request.form.get("right", "0"),
            request.form.get("bottom", "0"),
            request.form.get("left", "0"),
        ),
    )


@app.post("/pdf/ocr-searchable")
def make_pdf_searchable():
    return _process_pdf_upload("searchable", pdf_ocr_searchable, pass_directory=True)


@app.post("/pdf/repair")
def repair_pdf():
    return _process_pdf_upload("repaired", lambda source, output: pdf_repair(source, output))


@app.post("/pdf/compare")
def compare_pdfs():
    directory = None
    try:
        first, second = request.files.get("file"), request.files.get("second_file")
        if not first or not first.filename or not second or not second.filename:
            raise ValueError("Upload two PDFs to compare.")
        if not first.filename.lower().endswith(".pdf") or not second.filename.lower().endswith(
            ".pdf"
        ):
            raise ValueError("Only PDF files are supported.")
        directory = tempfile.mkdtemp(prefix="opticonverter-")
        first_path = Path(directory) / "first.pdf"
        second_path = Path(directory) / "second.pdf"
        first.save(first_path)
        second.save(second_path)
        if not first_path.stat().st_size or not second_path.stat().st_size:
            raise ValueError("Both PDFs must contain data.")
        output = Path(directory) / "comparison.pdf"
        pdf_compare(first_path, second_path, output)
        checked_output(output)
        return send_result(directory, output, "comparison.pdf")
    except (ValueError, RuntimeError, OSError, PdfReadError) as exc:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
        return fail(str(exc), 422)


@app.post("/pdf/to-pptx")
def pdf_to_powerpoint():
    return _process_pdf_upload(
        "powerpoint",
        lambda source, output, directory: pdf_to_pptx(
            source, output, request.form.get("mode", "visual"), directory
        ),
        ".pptx",
        pass_directory=True,
    )


@app.post("/pdf/to-pdfa")
def convert_pdf_to_pdfa():
    return _process_pdf_upload(
        "pdfa",
        lambda source, output, directory: pdf_to_pdfa(source, output, directory),
        pass_directory=True,
    )


@app.post("/pdf/annotate")
def annotate_pdf():
    def annotate(source, output, directory):
        uploaded_image = request.files.get("image")
        image_path = None
        if uploaded_image and uploaded_image.filename:
            if Path(uploaded_image.filename).suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                raise ValueError("Annotation images must be PNG or JPG files.")
            image_path = (
                Path(directory) / f"annotation-image{Path(uploaded_image.filename).suffix.lower()}"
            )
            uploaded_image.save(image_path)
        pdf_annotate(
            source,
            output,
            request.form.get("annotations", ""),
            image_path,
        )

    return _process_pdf_upload("annotated", annotate, pass_directory=True)


@app.post("/pdf/redact")
def redact_pdf():
    return _process_pdf_upload(
        "redacted",
        lambda source, output: pdf_redact(source, output, request.form.get("redactions", "")),
    )


@app.post("/pdf/sign")
def sign_pdf():
    def sign(source, output, directory):
        mode = request.form.get("mode", "visual")
        if mode == "visual":
            signature = request.files.get("signature")
            if not signature or not signature.filename:
                raise ValueError("Upload a PNG or JPG signature image.")
            if Path(signature.filename).suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                raise ValueError("Signature images must be PNG or JPG files.")
            signature_path = (
                Path(directory) / f"signature-image{Path(signature.filename).suffix.lower()}"
            )
            signature.save(signature_path)
            pdf_sign_visual(
                source,
                output,
                signature_path,
                request.form.get("page", "1"),
                request.form.get("x", "36"),
                request.form.get("y", "700"),
                request.form.get("width", "180"),
                request.form.get("height", "48"),
            )
        elif mode == "certificate":
            certificate = request.files.get("certificate")
            if not certificate or not certificate.filename:
                raise ValueError("Upload a PKCS#12 certificate file (.p12 or .pfx).")
            if Path(certificate.filename).suffix.lower() not in {".p12", ".pfx"}:
                raise ValueError("Use a PKCS#12 certificate file (.p12 or .pfx).")
            certificate_path = Path(directory) / "signing-certificate.p12"
            certificate.save(certificate_path)
            pdf_sign_certificate(
                source, output, certificate_path, request.form.get("certificate_password", "")
            )
        else:
            raise ValueError("Choose visual or certificate signing.")

    return _process_pdf_upload("signed", sign, pass_directory=True)


@app.post("/pdf/forms")
def update_pdf_forms():
    return _process_pdf_upload(
        "form",
        lambda source, output: pdf_forms(
            source,
            output,
            request.form.get("mode", "fill"),
            request.form.get("fields", ""),
        ),
    )


@app.post("/pdf/to-markdown")
def pdf_to_markdown_file():
    return _process_pdf_upload(
        "markdown", lambda source, output: pdf_to_markdown(source, output), ".md"
    )


@app.errorhandler(413)
def too_large(_error):
    return fail("Files must be 50 MB or smaller.", 413)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
