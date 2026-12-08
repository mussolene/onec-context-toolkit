"""Read-only SQLite VFS for the Zstandard seekable format."""

from __future__ import annotations

from pathlib import Path
import shutil

import apsw
from pyzstd import SeekableZstdFile


class SeekableFile:
    def __init__(self, path: str):
        self.stream = SeekableZstdFile(path, "rb")
        self.size = self.stream.seek_table_info[2]

    def xRead(self, amount: int, offset: int) -> bytes:
        self.stream.seek(offset)
        return self.stream.read(amount)

    def xFileSize(self) -> int:
        return self.size

    def xClose(self) -> None:
        self.stream.close()

    def xDeviceCharacteristics(self) -> int:
        return apsw.SQLITE_IOCAP_IMMUTABLE

    def xSectorSize(self) -> int:
        return 4096

    def xFileControl(self, op: int, pointer: int) -> bool:
        return False


class SeekableVFS(apsw.VFS):
    def xOpen(self, name, flags):
        if not (flags[0] & apsw.SQLITE_OPEN_MAIN_DB):
            raise apsw.CantOpenError(
                "The seekable SQLite VFS opens only the main database"
            )
        if not (flags[0] & apsw.SQLITE_OPEN_READONLY):
            raise apsw.ReadOnlyError("The seekable SQLite VFS is read-only")
        flags[1] = apsw.SQLITE_OPEN_READONLY
        return SeekableFile(
            name.filename() if isinstance(name, apsw.URIFilename) else name
        )


VFS_NAME = "onec-zstd-seekable"
VFS = SeekableVFS(VFS_NAME, "")


def write_seekable_db(source: Path, destination: Path) -> int:
    with (
        source.open("rb") as plain,
        SeekableZstdFile(
            destination, "wb", level_or_option=9, max_frame_content_size=128 * 1024
        ) as archive,
    ):
        shutil.copyfileobj(plain, archive)
    # The source has already passed SQLite's integrity check. Compare the
    # whole byte stream sequentially instead of rescanning B-trees via the VFS.
    with source.open("rb") as plain, SeekableZstdFile(destination, "rb") as archive:
        while block := plain.read(1024 * 1024):
            if archive.read(len(block)) != block:
                raise ValueError("The seekable SQLite archive differs from its source")
        if archive.read(1):
            raise ValueError("The seekable SQLite archive has trailing data")
    return destination.stat().st_size
