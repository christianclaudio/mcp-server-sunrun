"""Local file checks for the upload tools: path, size cap, type allowlist, MD5.

Upload tools take a local file path, never file bytes in the tool arguments. Each file must
be an absolute path to a readable regular file under the size cap. Its type comes from the
file extension (or an explicit ``content_type``) and must be on the tool's allowlist, and the
first bytes must match that type (a PDF starts with ``%PDF-``, a PNG with its signature, and
so on), so a renamed key file or archive is refused before anything is read into a request.

File bytes and their base64 form never appear in a result, an error or a log line: a
``LocalFile`` shows only its name, type, size and MD5.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sunrun_mcp.errors import InputValidationError

MiB = 1024 * 1024

MAX_ATTACHMENT_BYTES = 25 * MiB
"""Largest proposal document uploaded to S3 through ``sunrun_proposal_document_attach``."""

MAX_INLINE_FILE_BYTES = 4 * MiB
"""Largest single file sent inline (base64 in the JSON body) by the milestone and photo tools."""

MAX_INLINE_TOTAL_BYTES = 4 * MiB
"""Largest total of the files in one inline upload call. Base64 adds a third on the wire, so
4 MiB of files is about 5.4 MiB of JSON, under the 6 MB synchronous Apex heap limit."""

MAX_INLINE_FILES = 10
"""Most files in one inline upload call."""

EXTENSION_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
"""File extension to content type. Types outside this map are never uploaded."""

DOCUMENT_TYPES = frozenset({"application/pdf", "image/jpeg", "image/png", "image/tiff"})
"""Types accepted for proposal documents and milestone proof."""

PHOTO_TYPES = frozenset({"image/jpeg", "image/png"})
"""Types accepted for photo proof."""

_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "application/pdf": (b"%PDF-",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/tiff": (b"II*\x00", b"MM\x00*"),
}

MAX_FILENAME_LENGTH = 255


@dataclass(frozen=True)
class LocalFile:
    """A checked local file. ``data`` is kept out of ``repr`` and every preview."""

    path: str
    filename: str
    content_type: str
    size: int
    content_md5: str
    data: bytes = field(repr=False)

    def preview(self) -> dict[str, Any]:
        """Name, type, size and base64 MD5: what a dry run or a result shows of the file."""
        return {
            "fileName": self.filename,
            "contentType": self.content_type,
            "size": self.size,
            "contentMd5": self.content_md5,
        }

    def base64(self) -> str:
        """The file body as base64, for an inline upload body only."""
        return base64.b64encode(self.data).decode("ascii")


def check_filename(value: str, name: str = "file_name") -> str:
    """Return a file name with no path separator or control character, else raise."""
    text = value.strip()
    if not text or len(text) > MAX_FILENAME_LENGTH:
        raise InputValidationError(f"{name} must be 1 to {MAX_FILENAME_LENGTH} characters.")
    if any(char in text for char in "/\\") or text in (".", ".."):
        raise InputValidationError(f"{name} must be a file name, not a path.")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise InputValidationError(f"{name} must not contain control characters.")
    return text


def _read_checked(
    file_path: str,
    allowed: Collection[str],
    max_bytes: int,
    content_type: str | None,
    filename: str | None,
    name: str,
) -> LocalFile:
    if not isinstance(file_path, str) or not file_path.strip():
        raise InputValidationError(f"{name} must be a non-empty path.")
    if "\x00" in file_path:
        raise InputValidationError(f"{name} must not contain a NUL character.")
    raw = Path(file_path.strip()).expanduser()
    if not raw.is_absolute():
        raise InputValidationError(f"{name} must be an absolute path.")
    try:
        path = raw.resolve(strict=True)
    except OSError:
        raise InputValidationError(f"{name} does not exist: {raw}") from None
    if not path.is_file():
        raise InputValidationError(f"{name} is not a regular file: {raw}")
    shown = check_filename(filename if filename is not None else path.name, "file_name")
    if content_type is None:
        content_type = EXTENSION_TYPES.get(path.suffix.lower())
        if content_type is None:
            raise InputValidationError(
                f"{name} has an unsupported file extension {path.suffix or '(none)'!r}; "
                f"allowed types: {', '.join(sorted(allowed))}."
            )
    content_type = content_type.strip().lower()
    if content_type not in allowed:
        raise InputValidationError(
            f"content type {content_type!r} is not allowed here; "
            f"allowed types: {', '.join(sorted(allowed))}."
        )
    try:
        with path.open("rb") as handle:
            # One byte past the cap is enough to know the file is too large.
            data = handle.read(max_bytes + 1)
    except OSError:
        raise InputValidationError(f"{name} cannot be read: {raw}") from None
    if not data:
        raise InputValidationError(f"{name} is empty: {raw}")
    if len(data) > max_bytes:
        raise InputValidationError(f"{name} is larger than the {max_bytes}-byte limit: {raw}")
    if not data.startswith(_SIGNATURES[content_type]):
        raise InputValidationError(
            f"{name} does not look like {content_type}: its first bytes do not match: {raw}"
        )
    digest = hashlib.md5(data, usedforsecurity=False).digest()
    return LocalFile(
        path=str(path),
        filename=shown,
        content_type=content_type,
        size=len(data),
        content_md5=base64.b64encode(digest).decode("ascii"),
        data=data,
    )


async def load_local_file(
    file_path: str,
    *,
    allowed: Collection[str],
    max_bytes: int,
    content_type: str | None = None,
    filename: str | None = None,
    name: str = "file_path",
) -> LocalFile:
    """Check and read one local file on a worker thread; raise ``InputValidationError``.

    ``content_type`` overrides the type the extension gives (it must still be allowed and
    match the file's first bytes). ``filename`` overrides the name sent to Sunrun.
    """
    return await asyncio.to_thread(
        _read_checked, file_path, allowed, max_bytes, content_type, filename, name
    )


async def load_inline_files(
    entries: list[tuple[str, str | None]],
    *,
    allowed: Collection[str],
) -> list[LocalFile]:
    """Load ``(file_path, file_name)`` pairs for an inline upload under the count and size caps."""
    if not entries:
        raise InputValidationError("files must list at least one file.")
    if len(entries) > MAX_INLINE_FILES:
        raise InputValidationError(f"files may list at most {MAX_INLINE_FILES} files.")
    loaded: list[LocalFile] = []
    total = 0
    for index, (file_path, file_name) in enumerate(entries):
        item = await load_local_file(
            file_path,
            allowed=allowed,
            max_bytes=MAX_INLINE_FILE_BYTES,
            filename=file_name,
            name=f"files[{index}].file_path",
        )
        total += item.size
        if total > MAX_INLINE_TOTAL_BYTES:
            raise InputValidationError(
                f"files total more than {MAX_INLINE_TOTAL_BYTES} bytes; split the upload."
            )
        loaded.append(item)
    return loaded
