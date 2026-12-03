"""Remove open passwords from supported documents when the current password is known."""

from pathlib import Path
from zipfile import BadZipFile, ZipFile

import msoffcrypto
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError


SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx"}
MAX_PASSWORD_LENGTH = 1024
OFFICE_MAIN_PARTS = {
    ".docx": "word/document.xml",
    ".pptx": "ppt/presentation.xml",
    ".xlsx": "xl/workbook.xml",
}


class PasswordRemovalError(ValueError):
    """Raised when a document cannot be unlocked with the supplied password."""


def is_password_protected(source, extension):
    extension = extension.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("Supported files are PDF, DOCX, PPTX, and XLSX.")

    if extension == ".pdf":
        try:
            return PdfReader(str(source)).is_encrypted
        except (PdfReadError, OSError) as exc:
            raise ValueError("This PDF could not be analyzed.") from exc

    try:
        with Path(source).open("rb") as source_file:
            office_file = msoffcrypto.OfficeFile(source_file)
            if office_file.is_encrypted():
                return True
    except msoffcrypto.exceptions.FileFormatError as exc:
        if _is_unencrypted_office_package(source, extension):
            return False
        raise ValueError("This Office document could not be analyzed.") from exc
    except (OSError, msoffcrypto.exceptions.ParseError) as exc:
        raise ValueError("This Office document could not be analyzed.") from exc

    if _is_unencrypted_office_package(source, extension):
        return False
    raise ValueError("This Office document could not be analyzed.")


def _is_unencrypted_office_package(source, extension):
    try:
        with ZipFile(source) as office_package:
            parts = set(office_package.namelist())
    except (BadZipFile, OSError):
        return False
    return "[Content_Types].xml" in parts and OFFICE_MAIN_PARTS[extension] in parts


def remove_open_password(source, output, extension, password):
    extension = extension.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("Supported files are PDF, DOCX, PPTX, and XLSX.")
    if not password:
        raise ValueError("Enter the document's current password.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError("Passwords must be 1024 characters or fewer.")

    if extension == ".pdf":
        _remove_pdf_password(source, output, password)
    else:
        _remove_office_password(source, output, password)


def _remove_pdf_password(source, output, password):
    try:
        reader = PdfReader(str(source))
        if not reader.is_encrypted:
            raise ValueError("This PDF is not password-protected.")
        if not reader.decrypt(password):
            raise PasswordRemovalError("The password is incorrect.")
        writer = PdfWriter()
        writer.clone_document_from_reader(reader)
        with Path(output).open("wb") as stream:
            writer.write(stream)
    except PasswordRemovalError:
        raise
    except (PdfReadError, OSError) as exc:
        raise PasswordRemovalError("This PDF could not be unlocked.") from exc


def _remove_office_password(source, output, password):
    try:
        with Path(source).open("rb") as source_file:
            office_file = msoffcrypto.OfficeFile(source_file)
            if not office_file.is_encrypted():
                raise ValueError("This document is not password-protected.")
            office_file.load_key(password=password, verify_password=True)
            with Path(output).open("wb") as output_file:
                office_file.decrypt(output_file, verify_integrity=True)
    except ValueError:
        raise
    except (msoffcrypto.exceptions.InvalidKeyError, msoffcrypto.exceptions.DecryptionError) as exc:
        raise PasswordRemovalError(
            "The password is incorrect or the document could not be unlocked."
        ) from exc
    except (
        OSError,
        msoffcrypto.exceptions.FileFormatError,
        msoffcrypto.exceptions.ParseError,
    ) as exc:
        raise PasswordRemovalError("This Office document could not be unlocked.") from exc
