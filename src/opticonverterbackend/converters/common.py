"""Shared process helpers and conversion errors."""

import shutil
import subprocess
import tempfile
from pathlib import Path

MAX_CAPTURED_STDOUT_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_PROCESS_ERROR_BYTES = 16 * 1024


class ConversionFailure(ValueError):
    """A conversion could not be completed with the supplied file or tools."""


def tool(name):
    path = shutil.which(name)
    if not path:
        raise ConversionFailure(f"{name} is required for this conversion.")
    return path


def run(command, timeout=120, capture_stdout=True):
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        try:
            result = subprocess.run(
                command,
                check=False,
                stdout=stdout_file if capture_stdout else subprocess.DEVNULL,
                stderr=stderr_file,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise ConversionFailure(
                f"{Path(command[0]).name} is required for this conversion."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ConversionFailure("The conversion exceeded the two-minute time limit.") from exc

        stderr_file.seek(0, 2)
        stderr_file.seek(max(0, stderr_file.tell() - MAX_PROCESS_ERROR_BYTES))
        stderr = stderr_file.read(MAX_PROCESS_ERROR_BYTES)
        if result.returncode:
            detail = stderr.decode(errors="replace").strip()
            raise ConversionFailure(detail or "The conversion tool could not process this file.")

        stdout = b""
        if capture_stdout:
            stdout_file.seek(0, 2)
            if stdout_file.tell() > MAX_CAPTURED_STDOUT_BYTES:
                raise ConversionFailure("The conversion tool output exceeded the processing limit.")
            stdout_file.seek(0)
            stdout = stdout_file.read(MAX_CAPTURED_STDOUT_BYTES + 1)

    return subprocess.CompletedProcess(command, result.returncode, stdout, stderr)
