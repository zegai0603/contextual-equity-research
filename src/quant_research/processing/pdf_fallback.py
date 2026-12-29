"""Finite native text extraction for PDFs beyond pypdf's content-stream budget."""

import fcntl
import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from typing import Any

from pypdf.errors import LimitReachedError, PdfReadError

POPPLER_PACKAGE_VERSION = "25.03.0-5+deb13u4"
MAXIMUM_OUTPUT_BYTES = 10_000_000


@lru_cache(maxsize=1)
def _check_parser_version() -> None:
    try:
        package = subprocess.run(
            ["dpkg-query", "-W", "-f=${Version}", "poppler-utils"],
            capture_output=True,
            timeout=2,
            check=True,
        )
        version = subprocess.run(["pdftotext", "-v"], capture_output=True, timeout=2, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise LimitReachedError("bounded_pdf_parser_unavailable") from error
    if package.stdout.decode().strip() != POPPLER_PACKAGE_VERSION or version.stderr.splitlines()[
        :1
    ] != [b"pdftotext version 25.03.0"]:
        raise LimitReachedError("bounded_pdf_parser_version_mismatch")


def bounded_pdf_pages(content: bytes, page_count: int) -> list[str]:
    """Keep every page, including blanks; resource failure never returns partial text."""
    if len(content) > 100_000_000 or not 0 < page_count <= 10_000:
        raise LimitReachedError("bounded_pdf_input_limit")
    _check_parser_version()
    with _parser_lock():
        return _extract_pages(content, page_count)


@contextmanager
def _parser_lock() -> Iterator[None]:
    # Serialize the heavier parser across API/worker processes in this container.
    # A competing request gets a typed hold rather than another memory allocation.
    with (Path(gettempdir()) / "contextual-pdf-parser.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LimitReachedError("bounded_pdf_parser_busy") from error
        yield


def bounded_type3_pages(
    content: bytes,
    font_content: bytes,
    interpreted_paint: dict[str, Any],
    *,
    timeout_seconds: float = 30,
) -> list[str]:
    """Run the explicit source-bound decoder under the same process/overlap budget."""
    if any(not 0 < len(raw) <= 100_000_000 for raw in (content, font_content)):
        raise LimitReachedError("bounded_pdf_input_limit")
    if not 0 < timeout_seconds <= 30:
        raise LimitReachedError("bounded_pdf_parser_deadline")
    if version("pypdf") != "6.16.2" or version("fonttools") != "4.60.1":
        raise LimitReachedError("bounded_pdf_parser_version_mismatch")
    with _parser_lock(), TemporaryDirectory(prefix="contextual-pdf-type3-") as directory:
        paths = [
            Path(directory) / name
            for name in ("source.pdf", "font.pdf", "paint.json", "pages.json")
        ]
        paths[0].write_bytes(content)
        paths[1].write_bytes(font_content)
        paths[2].write_text(json.dumps(interpreted_paint))
        try:
            with paths[3].open("wb") as output:
                result = subprocess.run(
                    [
                        "prlimit",
                        "--as=536870912",
                        "--cpu=25",
                        f"--fsize={MAXIMUM_OUTPUT_BYTES}",
                        "--",
                        sys.executable,
                        "-m",
                        "quant_research.processing.pdf_type3",
                        *(str(path) for path in paths[:3]),
                    ],
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    # Optional numeric backends must obey this single-parser CPU
                    # budget rather than reserving a BLAS thread pool's stacks.
                    env=os.environ
                    | {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"},
                    timeout=timeout_seconds,
                    check=False,
                )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise LimitReachedError("bounded_pdf_parser_unavailable_or_deadline") from error
        if result.returncode in {-signal.SIGXCPU, -signal.SIGKILL, -signal.SIGXFSZ}:
            raise LimitReachedError("bounded_pdf_parser_resource_limit")
        if result.returncode:
            raise PdfReadError("bounded_type3_parser_failed")
        with paths[3].open("rb") as output:
            raw = output.read(MAXIMUM_OUTPUT_BYTES + 1)
        if len(raw) >= MAXIMUM_OUTPUT_BYTES:
            raise LimitReachedError("bounded_pdf_output_limit")
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, ValueError) as error:
            raise PdfReadError("bounded_type3_invalid_output") from error
        if isinstance(payload, dict) and isinstance(payload.get("failure"), str):
            raise PdfReadError(payload["failure"])
        if (
            not isinstance(payload, list)
            or len(payload) != interpreted_paint.get("pages")
            or not all(isinstance(page, str) for page in payload)
        ):
            raise PdfReadError("bounded_pdf_page_inventory_mismatch")
        return payload


def _extract_pages(content: bytes, page_count: int) -> list[str]:
    with TemporaryDirectory(prefix="contextual-pdf-") as directory:
        source = Path(directory) / "source.pdf"
        output = Path(directory) / "text.txt"
        source.write_bytes(content)
        try:
            with output.open("wb") as target:
                result = subprocess.run(
                    [
                        "prlimit",
                        "--as=536870912",
                        "--cpu=25",
                        f"--fsize={MAXIMUM_OUTPUT_BYTES}",
                        "--",
                        "pdftotext",
                        "-layout",
                        "-enc",
                        "UTF-8",
                        str(source),
                        "-",
                    ],
                    stdout=target,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise LimitReachedError("bounded_pdf_parser_unavailable_or_deadline") from error
        if result.returncode in {-signal.SIGXCPU, -signal.SIGKILL, -signal.SIGXFSZ}:
            raise LimitReachedError("bounded_pdf_parser_resource_limit")
        if result.returncode:
            raise PdfReadError("bounded_pdf_parser_failed")
        with output.open("rb") as stream:
            raw = stream.read(MAXIMUM_OUTPUT_BYTES + 1)
        if len(raw) >= MAXIMUM_OUTPUT_BYTES:
            raise LimitReachedError("bounded_pdf_output_limit")
        try:
            pages = raw.decode("utf-8").split("\f")
        except UnicodeDecodeError as error:
            raise PdfReadError("bounded_pdf_invalid_utf8") from error
        if len(pages) != page_count + 1 or pages[-1].strip():
            raise PdfReadError("bounded_pdf_page_inventory_mismatch")
        return pages[:-1]
