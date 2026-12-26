"""Read an uploaded YAML file or zip of YAML files (one copy for every file import).

The dbt, Cube, AtScale and Tessallite YAML imports accept the same upload shapes
under the same limits. Every refusal is a typed HTTP error: 413 over the size
limit, 400 for a wrong file type, an unreadable zip or a zip without YAML, and
422 for a file that is not UTF-8 text.
"""
from __future__ import annotations

import io
import lzma
import zipfile
import zlib
from collections.abc import Callable

from fastapi import HTTPException, UploadFile
from fastapi import status as http_status

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
_READ_CHUNK_BYTES = 65536
_YAML_SUFFIXES = (".yml", ".yaml")


async def read_yaml_upload(
    file: UploadFile,
    *,
    single_file_allowed: bool,
    wrong_type_detail: str,
    skip_dirs: frozenset[str] = frozenset({"__MACOSX"}),
    include_member: Callable[[str], bool] | None = None,
) -> tuple[dict[str, str], bool]:
    """Return ``(files, is_zip)``: each YAML file's name and text.

    A zip yields every YAML member except unsafe paths and members under a
    directory named in ``skip_dirs``. A caller can select which members to read
    and check for its required files. A single YAML file, where allowed, yields
    one entry under its upload name.
    """
    filename = file.filename or ""
    is_zip = filename.endswith(".zip")
    if not is_zip and not (single_file_allowed and filename.endswith(_YAML_SUFFIXES)):
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=wrong_type_detail)

    chunks, total = [], 0
    while chunk := await file.read(_READ_CHUNK_BYTES):
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Upload exceeds 50 MB limit",
            )
        chunks.append(chunk)
    content = b"".join(chunks)

    if not is_zip:
        return {filename: _decode(content, filename)}, False

    files: dict[str, str] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = archive.infolist()
            if sum(info.file_size for info in members) > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Uncompressed zip contents exceed 50 MB limit")
            for member in members:
                name = member.filename
                if ".." in name or name.startswith("/") or not name.endswith(_YAML_SUFFIXES):
                    continue
                if skip_dirs.intersection(name.replace("\\", "/").split("/")):
                    continue
                if include_member is not None and not include_member(name):
                    continue
                if member.flag_bits & 0x1:  # ZIP general-purpose encrypted bit
                    raise HTTPException(
                        status_code=http_status.HTTP_400_BAD_REQUEST,
                        detail=f"File '{name}' is encrypted. Upload an unencrypted ZIP archive.",
                    )
                try:
                    data = archive.read(member)
                except (RuntimeError, OSError, EOFError, lzma.LZMAError, zlib.error) as exc:
                    raise HTTPException(
                        status_code=http_status.HTTP_400_BAD_REQUEST,
                        detail=f"Cannot read '{name}' from the ZIP archive. Recreate the archive and retry.",
                    ) from exc
                files[name] = _decode(data, name)
    except (zipfile.BadZipFile, UnicodeDecodeError, NotImplementedError) as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="Invalid zip file") from exc
    if not files and include_member is None:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="No YAML files found in zip")
    return files, True


def _decode(content: bytes, name: str) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"File '{name}' is not UTF-8 text. Save it as UTF-8 and upload it again.",
        ) from exc
