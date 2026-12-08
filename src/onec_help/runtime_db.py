"""Open plain, archived, and seekable SQLite knowledge packs."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from onec_help.zstd_compat import decompress_path


def cached_extract_path(path: Path, cache_name: str = "query_cache") -> Path:
    # Cache identity includes the source path; equal names and sizes may belong to different workspaces.
    root = Path(
        os.environ.get(
            "ONEC_CONTEXT_CACHE_DIR", str(Path.home() / ".cache" / "onec-context")
        )
    ).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    stat = path.stat()
    identity = f"{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
    source_key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:20]
    return root / (
        source_key + "." + hashlib.sha256(identity.encode()).hexdigest() + ".db"
    )


def extract_once(path: Path, out_path: Path) -> None:
    # The temporary file shares the destination filesystem, making publication atomic.
    fd, temporary = tempfile.mkstemp(prefix=".onec-", suffix=".db", dir=out_path.parent)
    os.close(fd)
    tmp = Path(temporary)
    try:
        decompress_path(path, tmp)
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)


def ensure_sqlite_db(
    path: Path, *, cache_name: str = "query_cache"
) -> tuple[Path, bool]:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Knowledge pack does not exist: {path}")
    if path.suffix != ".zst":
        return path, False
    cache = cached_extract_path(path, cache_name)
    if not cache.is_file():
        extract_once(path, cache)
    # Retire only older extractions of this exact source, after the new one exists.
    for old in cache.parent.glob(cache.name.split(".")[0] + ".*.db"):
        if old != cache:
            old.unlink(missing_ok=True)
    return cache, False


# The suffix distinguishes seekable files from legacy single-stream archives.
VFS_SUFFIX = ".db.zsvfs"
DEFAULT_PLATFORM_PACK = "platform.kb" + VFS_SUFFIX
LEGACY_PLATFORM_PACK = "platform.kb.db.zst"
PLATFORM_PACK_SELECTION = "platform.pack.json"


def installed_platform_pack(artifacts: Path) -> Path:
    selection = artifacts / PLATFORM_PACK_SELECTION
    if not selection.is_file():
        return artifacts / DEFAULT_PLATFORM_PACK
    name = json.loads(selection.read_text(encoding="utf-8"))
    if name not in (DEFAULT_PLATFORM_PACK, LEGACY_PLATFORM_PACK):
        raise ValueError(f"Invalid platform pack selection in {selection}")
    return artifacts / name


@contextmanager
def open_readonly_db(path: Path, *, named_rows: bool = False):
    path = path.expanduser().resolve(strict=True)
    if not path.name.endswith(VFS_SUFFIX):
        db, _ = ensure_sqlite_db(path)
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
            if named_rows:
                con.row_factory = sqlite3.Row
            yield con
        return

    try:
        import apsw
        from pyzstd import SeekableFormatError, ZstdError
        from onec_help.seekable_vfs import VFS_NAME
    except ImportError as exc:
        raise ValueError(
            "Seekable SQLite requires APSW and pyzstd. Run bootstrap --deps-only."
        ) from exc

    try:
        with closing(
            apsw.Connection(
                path.as_uri() + "?immutable=1",
                flags=apsw.SQLITE_OPEN_READONLY | apsw.SQLITE_OPEN_URI,
                vfs=VFS_NAME,
            )
        ) as con:
            con.execute("PRAGMA temp_store=MEMORY")
            if named_rows:
                con.row_trace = lambda cursor, row: dict(
                    zip((column[0] for column in cursor.description), row)
                )
            yield con
    except (apsw.Error, SeekableFormatError, ZstdError) as exc:
        raise sqlite3.DatabaseError(str(exc)) from exc
