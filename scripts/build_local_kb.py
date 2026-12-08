#!/usr/bin/env python3
"""Build compact local knowledge packs for 1C agents.

Modes:
- help:     HBK -> unpacked HTML -> structured JSONL -> kb.db.zst
- metadata: metadata XML export -> snapshot JSONL -> metadata.kb.db.zst
- standards: ITS markdown -> standards.kb.db.zst
- all:      run help + metadata

Output artifacts are designed for local/offline skill usage without Docker/Qdrant.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import tempfile
from collections import Counter
from collections.abc import Iterable
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from onec_help.runtime_db import VFS_SUFFIX, extract_once, open_readonly_db  # noqa: E402
from onec_help.zstd_compat import compress_path as zstd_compress_path  # noqa: E402


HELP_JSONL_FILES: tuple[str, ...] = (
    "api_members.jsonl",
    "api_objects.jsonl",
    "api_examples.jsonl",
    "api_links.jsonl",
    "api_topics.jsonl",
)
ITS_FRONTMATTER_RE = re.compile(r"^---\n.*?\n---\n+", re.DOTALL)

LANG_PATTERN = re.compile(r"_([a-z]{2})\.hbk$", re.IGNORECASE)
PLATFORM_VERSION_PATTERN = re.compile(r"^\d+(?:\.\d+){2,3}$")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _path_for_manifest(path: Path | str) -> str:
    resolved = Path(path).expanduser().resolve()
    try:
        return str(resolved.relative_to(REPO_ROOT)).replace("\\", "/")
    except ValueError:
        return str(resolved)


def _compact_text(value: Any, max_chars: int = 4000) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _name_from_row(row: dict[str, Any]) -> str:
    for key in ("full_name", "name", "object_name", "member_name", "title", "id"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _topic_path_from_row(row: dict[str, Any]) -> str:
    value = row.get("topic_path")
    if isinstance(value, str):
        return value.strip()
    return ""


def _versions_from_row(row: dict[str, Any]) -> list[str]:
    vv = row.get("versions")
    if isinstance(vv, list):
        out = [str(v).strip() for v in vv if str(v).strip()]
        return sorted(set(out))
    v = row.get("version")
    if isinstance(v, str) and v.strip():
        return [v.strip()]
    return []


def _text_payload_from_help_row(row: dict[str, Any], max_chars: int) -> str:
    # Search text is a preview; the original structured record is stored separately.
    fields = (
        "summary",
        "description",
        "signature",
        "syntax",
        "purpose",
        "params",
        "returns",
        "availability",
        "restrictions",
        "exceptions",
        "text",
        "code",
    )
    parts = []
    for key in fields:
        value = row.get(key)
        if value:
            text = (
                json.dumps(value, ensure_ascii=False)
                if isinstance(value, (dict, list))
                else str(value)
            )
            parts.append(f"{key}: {text}")
    return _compact_text("\n".join(parts), max_chars=max_chars)


def _jsonl_iter(path: Path):
    with path.open("r", encoding="utf-8") as fp:
        for number, raw in enumerate(fp, 1):
            line = raw.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSONL in {path.name}, line {number}"
                ) from exc


def _iter_markdown_files(root: Path):
    for path in sorted(root.rglob("*.md")):
        if not path.is_file():
            continue
        if path.name.startswith("_"):
            continue
        yield path


def _extract_md_title_description(
    markdown_text: str, fallback_title: str
) -> tuple[str, str]:
    text = ITS_FRONTMATTER_RE.sub("", markdown_text.strip())
    title = fallback_title
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("# "):
            title = line[2:].strip() or fallback_title
            break
    desc = ""
    for chunk in text.split("\n\n"):
        cleaned = _compact_text(chunk, max_chars=500)
        if cleaned and not cleaned.startswith("#"):
            desc = cleaned
            break
    return title, desc


@dataclass
class BuildStats:
    rows_total: int
    domain_counts: dict[str, int]
    versions_seen: dict[str, int]
    raw_input_bytes: int
    db_bytes: int
    zst_bytes: int
    db_path: str
    zst_path: str


def _file_sha256(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _safe_stem(path: Path) -> str:
    return re.sub(r"[^\w\-]", "_", path.stem)


def _language_from_filename(name: str) -> str | None:
    match = LANG_PATTERN.search(name)
    return match.group(1).lower() if match else None


def _hbk_label_from_stem(stem: str) -> str:
    return LANG_PATTERN.sub(".hbk", f"{stem}.hbk").rsplit(".", 1)[0]


def _looks_like_platform_version(name: str) -> bool:
    return bool(PLATFORM_VERSION_PATTERN.match((name or "").strip()))


def _preferred_hbk_dir(path: Path) -> Path:
    if path.name.lower() == "bin":
        return path
    return path


def _find_version_dirs(hbk_base: Path, version: str | None = None) -> list[Path]:
    wanted = (version or "").strip()
    found: list[Path] = []
    seen: set[Path] = set()
    for child in hbk_base.rglob("*"):
        if not child.is_dir():
            continue
        if wanted:
            if child.name != wanted:
                continue
        elif not _looks_like_platform_version(child.name):
            continue
        resolved = child.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        found.append(child)
    return sorted(found)


def _resolve_requested_hbk_sources(
    hbk_base: Path, versions: list[str]
) -> list[tuple[str, str]]:
    sources: list[tuple[str, str]] = []
    for version in versions:
        candidates = [
            hbk_base / version,
            hbk_base if hbk_base.name == version else None,
            hbk_base
            if hbk_base.name.lower() == "bin" and hbk_base.parent.name == version
            else None,
        ]
        candidates.extend(_find_version_dirs(hbk_base, version))
        selected: Path | None = None
        for candidate in candidates:
            if candidate is None or not candidate.is_dir():
                continue
            selected = _preferred_hbk_dir(candidate)
            break
        if selected is not None:
            sources.append((str(selected), version))
    return sources


def _discover_hbk_sources(hbk_base: Path) -> list[tuple[str, str]]:
    if hbk_base.name.lower() == "bin" and _looks_like_platform_version(
        hbk_base.parent.name
    ):
        return [(str(hbk_base), hbk_base.parent.name)]
    if _looks_like_platform_version(hbk_base.name):
        return [(str(_preferred_hbk_dir(hbk_base)), hbk_base.name)]

    discovered: list[tuple[str, str]] = []
    for child, version in discover_version_dirs(str(hbk_base)):
        if not _looks_like_platform_version(version):
            continue
        discovered.append((str(_preferred_hbk_dir(child)), version))
    if not discovered:
        for child in _find_version_dirs(hbk_base):
            discovered.append((str(_preferred_hbk_dir(child)), child.name))
    if discovered:
        return discovered
    return [(str(hbk_base), hbk_base.name or "default")]


def help_source_snapshot(
    hbk_base: Path, versions: list[str], languages: str = "ru"
) -> dict:
    """Bind a reusable help pack to exact source bytes and extractor implementation."""
    sources = (
        _resolve_requested_hbk_sources(hbk_base, versions)
        if versions
        else _discover_hbk_sources(hbk_base)
    )
    if versions and set(versions) != {v for _, v in sources}:
        raise ValueError(
            "Some requested platform versions are missing from the HBK source"
        )
    tasks = collect_hbk_tasks(
        [(Path(p), v) for p, v in sources], parse_languages_env(languages)
    )
    if not tasks:
        raise ValueError("No matching HBK files in the source")
    files = [
        {
            "path": str(p.relative_to(hbk_base)),
            "version": v,
            "language": lang,
            "sha256": _file_sha256(p),
        }
        for p, v, lang in tasks
    ]
    implementation = hashlib.sha256()
    for folder in (
        SRC_DIR / "onec_help" / "help_core",
        SRC_DIR / "onec_help" / "knowledge",
    ):
        for path in sorted(folder.glob("*.py")):
            implementation.update(path.name.encode())
            implementation.update(path.read_bytes())
    implementation.update(Path(__file__).read_bytes())
    return {"files": files, "builder": implementation.hexdigest(), "schema_version": 2}


def _write_hbk_info(
    out_dir: Path,
    *,
    source_file: str,
    label: str,
    version: str,
    language: str,
    file_hash: str,
) -> None:
    payload = {
        "source_file": source_file,
        "label": label,
        "version": version,
        "language": language,
        "hash": file_hash,
    }
    (out_dir / ".hbk_info.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def discover_version_dirs(base_path: Path | str) -> list[tuple[Path, str]]:
    base = Path(base_path).expanduser().resolve()
    if not base.is_dir():
        return []
    out: list[tuple[Path, str]] = []
    for child in sorted(base.iterdir()):
        if child.name.startswith(".") or not child.is_dir():
            continue
        out.append((child, child.name))
    return out


def parse_languages_env(value: str | None) -> list[str] | None:
    if not value or not value.strip():
        return None
    raw = value.strip().lower()
    if raw == "all":
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def collect_hbk_tasks(
    source_dirs_with_versions: list[tuple[Path, str]],
    languages: list[str] | None,
) -> list[tuple[Path, str, str]]:
    tasks: list[tuple[Path, str, str]] = []
    allowed = {item.lower() for item in languages or []}
    for source_dir, version in source_dirs_with_versions:
        for path in sorted(source_dir.rglob("*.hbk")):
            if not path.is_file():
                continue
            language = _language_from_filename(path.name)
            if language is None:
                continue
            if allowed and language not in allowed:
                continue
            tasks.append((path, version, language))
    return tasks


def run_unpack_sync(
    source_dirs_with_versions: list[tuple[Path | str, str]],
    output_dir: Path | str,
    languages: list[str] | None,
    max_workers: int = 4,
    verbose: bool = True,
) -> int:
    from onec_help.help_core.unpack import unpack_hbk

    output_base = Path(output_dir).expanduser().resolve()
    output_base.mkdir(parents=True, exist_ok=True)
    pairs = [
        (Path(path).expanduser().resolve(), version)
        for path, version in source_dirs_with_versions
    ]
    tasks = collect_hbk_tasks(pairs, languages)
    count = 0
    for path, version, language in tasks:
        safe_stem = _safe_stem(path)
        out_sub = output_base / version / safe_stem
        out_sub.mkdir(parents=True, exist_ok=True)
        file_hash = _file_sha256(path) or ""
        info_path = out_sub / ".hbk_info.json"
        if info_path.is_file() and file_hash:
            try:
                info = json.loads(info_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                info = {}
            if info.get("hash") == file_hash:
                if verbose:
                    print(f"[unpack-sync] skip unchanged {version}/{safe_stem}")
                continue
        unpack_hbk(path, out_sub)
        _write_hbk_info(
            out_sub,
            source_file=path.name,
            label=_hbk_label_from_stem(safe_stem),
            version=version,
            language=language,
            file_hash=file_hash,
        )
        if verbose:
            print(f"[unpack-sync] {version}/{safe_stem}")
        count += 1
        if max_workers <= 0:
            break
    return count


def _create_docs_db(db_path: Path) -> sqlite3.Connection:
    _ensure_parent(db_path)
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    cur.execute("PRAGMA journal_mode=OFF")
    cur.execute("PRAGMA synchronous=OFF")
    cur.execute("PRAGMA temp_store=MEMORY")
    cur.execute("PRAGMA cache_size=-80000")
    cur.execute(
        """
        CREATE TABLE docs(
            id INTEGER PRIMARY KEY,
            domain TEXT NOT NULL,
            name TEXT,
            topic_path TEXT,
            version TEXT,
            versions_json TEXT,
            payload TEXT,
            record_json TEXT NOT NULL DEFAULT '{}',
            name_key TEXT,
            topic_key TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE VIRTUAL TABLE docs_fts
        USING fts5(name, payload, content='docs', content_rowid='id')
        """
    )
    cur.execute("PRAGMA user_version=2")
    con.commit()
    return con


def _record_search_text(value: Any) -> str:
    """Index decoded values so escaped JSON newlines cannot merge search tokens."""
    if isinstance(value, dict):
        return " ".join(
            f"{key} {_record_search_text(item)}" for key, item in value.items()
        )
    if isinstance(value, list):
        return " ".join(_record_search_text(item) for item in value)
    return "" if value is None else str(value)


def _finalize_docs_db(con: sqlite3.Connection) -> None:
    cur = con.cursor()
    if cur.execute("SELECT count(*) FROM docs").fetchone()[0] == 0:
        raise ValueError(
            "No knowledge records were built; refusing to publish an empty pack"
        )
    reader = con.execute("SELECT id, name, topic_path FROM docs")
    while rows := reader.fetchmany(2000):
        cur.executemany(
            "UPDATE docs SET name_key=?, topic_key=? WHERE id=?",
            [
                ((name or "").casefold(), (topic or "").casefold(), rid)
                for rid, name, topic in rows
            ],
        )
    cur.execute("CREATE INDEX idx_docs_name_key ON docs(name_key)")
    cur.execute("CREATE INDEX idx_docs_topic_key ON docs(topic_key)")
    cur.execute(
        "CREATE TABLE doc_versions(doc_id INTEGER, version TEXT, PRIMARY KEY(version, doc_id))"
    )
    cur.execute(
        "INSERT OR IGNORE INTO doc_versions SELECT docs.id, j.value FROM docs, json_each(docs.versions_json) j"
    )
    indexes = [("docs_fts", "!=")]
    if cur.execute("SELECT 1 FROM docs WHERE domain='release_notes' LIMIT 1").fetchone():
        cur.execute(
            "CREATE VIRTUAL TABLE release_notes_fts USING fts5(name, payload, content='')"
        )
        indexes.append(("release_notes_fts", "="))
    for table, comparison in indexes:
        reader = con.execute(
            f"SELECT id, name, payload, record_json FROM docs WHERE domain {comparison} 'release_notes'"
        )
        while rows := reader.fetchmany(2000):
            cur.executemany(
                f"INSERT INTO {table}(rowid, name, payload) VALUES (?, ?, ?)",
                [
                    (rid, name, payload + " " + _record_search_text(json.loads(record)))
                    for rid, name, payload, record in rows
                ],
            )
    cur.execute("CREATE INDEX idx_docs_domain ON docs(domain)")
    cur.execute("CREATE INDEX idx_docs_version ON docs(version)")
    con.commit()
    cur.execute("VACUUM")
    con.commit()
    if cur.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Built SQLite pack failed integrity validation")


def _pack_zstd(src_db: Path, out_zst: Path) -> int:
    _ensure_parent(out_zst)
    fd, name = tempfile.mkstemp(prefix=".onec-pack-", suffix=VFS_SUFFIX if out_zst.name.endswith(VFS_SUFFIX) else ".tmp", dir=out_zst.parent)
    os.close(fd)
    staging = Path(name)
    try:
        if out_zst.name.endswith(VFS_SUFFIX):
            from onec_help.seekable_vfs import write_seekable_db

            return_size = write_seekable_db(src_db, staging)
            # Validate the generated file through the same VFS used by queries.
            with open_readonly_db(staging) as db:
                if db.execute("SELECT id FROM docs ORDER BY id LIMIT 1").fetchone() is None:
                    raise ValueError("Built seekable SQLite pack is empty")
        else:
            return_size = zstd_compress_path(src_db, staging, level=6)
        os.replace(staging, out_zst)
        return return_size
    finally:
        staging.unlink(missing_ok=True)


def _exact_help_key(row: dict[str, Any]) -> bytes:
    content = {
        key: value
        for key, value in row.items()
        if key not in {"id", "content_hash", "version", "versions"}
    }
    canonical = json.dumps(
        content, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).digest()


def _index_help_domain(
    con: sqlite3.Connection,
    domain: str,
    sources: Iterable[tuple[Iterable[dict[str, Any]], set[str], bool]],
    next_id: int,
    max_payload_chars: int,
) -> tuple[int, Counter[str]]:
    """Store the first copy and union its version membership before indexing."""
    insert = """
        INSERT INTO docs(id, domain, name, topic_path, version, versions_json, payload, record_json)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?)
    """
    groups: dict[bytes, tuple[int, set[str]]] = {}
    updates: dict[int, set[str]] = {}
    batch = []
    for records, filt, exclude in sources:
        for row in records:
            all_versions = set(_versions_from_row(row))
            versions = all_versions
            if filt:
                versions = all_versions - filt if exclude else all_versions & filt
            if not versions:
                continue
            key = _exact_help_key(row)
            if key in groups:
                row_id, known = groups[key]
                if versions - known:
                    known.update(versions)
                    updates[row_id] = known
                continue
            groups[key] = (next_id, versions)
            ordered = sorted(versions)
            if versions != all_versions:
                row = {**row, "version": ordered[-1], "versions": ordered}
            batch.append(
                (
                    next_id,
                    domain,
                    _name_from_row(row),
                    _topic_path_from_row(row),
                    ordered[0],
                    json.dumps(ordered, ensure_ascii=False),
                    _text_payload_from_help_row(row, max_chars=max_payload_chars),
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")),
                )
            )
            next_id += 1
            if len(batch) >= 2000:
                con.executemany(insert, batch)
                batch.clear()
    con.executemany(insert, batch)
    version_updates = []
    for row_id, versions in updates.items():
        ordered = sorted(versions)
        encoded = json.dumps(ordered, ensure_ascii=False)
        version_updates.append((ordered[0], encoded, ordered[-1], encoded, row_id))
    con.executemany(
        """UPDATE docs SET version=?, versions_json=?,
           record_json=json_set(record_json, '$.version', ?, '$.versions', json(?))
           WHERE id=?""",
        version_updates,
    )
    counts = Counter(version for _, versions in groups.values() for version in versions)
    return len(groups), counts


def _build_help_jsonl(
    jsonl_dir: Path | None,
    db_path: Path,
    out_zst: Path,
    selected_versions: set[str],
    max_payload_chars: int,
    keep_db: bool,
    *,
    base_db: Path | None = None,
    release_notes: tuple[Path, str] | None = None,
) -> BuildStats:
    files = {
        Path(name).stem: jsonl_dir / name
        for name in HELP_JSONL_FILES
        if jsonl_dir is not None and (jsonl_dir / name).is_file()
    }
    if jsonl_dir is not None and not files:
        raise ValueError(f"No structured help JSONL files found in {jsonl_dir}")
    incoming: set[str] = set()
    if base_db or selected_versions:
        for path in files.values():
            for row in _jsonl_iter(path):
                incoming.update(_versions_from_row(row))
    if missing := selected_versions - incoming:
        raise ValueError(
            f"Requested platform versions missing from input: {', '.join(sorted(missing))}"
        )
    refreshed = selected_versions or incoming

    domain_counts: Counter[str] = Counter()
    versions_seen: Counter[str] = Counter()
    rows_total = 0
    raw_input_bytes = sum(path.stat().st_size for path in files.values())
    if release_notes:
        raw_input_bytes += release_notes[0].stat().st_size
    base = (
        open_readonly_db(base_db)
        if base_db
        else nullcontext(None)
    )
    with base as previous, closing(_create_docs_db(db_path)) as con:
        if previous is not None and previous.execute(
            "pragma user_version"
        ).fetchone() != (2,):
            raise ValueError("The base help pack must use SQLite schema 2")
        domains = [Path(name).stem for name in HELP_JSONL_FILES] + ["release_notes"]
        if previous is not None:
            base_domains = {
                row[0] for row in previous.execute("SELECT DISTINCT domain FROM docs")
            }
            if not base_domains or base_domains - set(domains):
                raise ValueError(
                    "The base pack must contain platform help or release notes"
                )
        for domain in domains:
            sources = []
            if previous is not None and not (
                domain == "release_notes" and release_notes
            ):
                old_rows = previous.execute(
                    "SELECT record_json FROM docs WHERE domain=? ORDER BY id", (domain,)
                )
                sources.append(
                    (
                        (json.loads(raw) for (raw,) in old_rows),
                        refreshed if domain in files else set(),
                        True,
                    )
                )
            if domain in files:
                sources.append((_jsonl_iter(files[domain]), selected_versions, False))
            if domain == "release_notes" and release_notes:
                from onec_help.help_core.release_notes import iter_release_notes

                sources.append((iter_release_notes(*release_notes), set(), False))
            stored, counts = _index_help_domain(
                con, domain, sources, rows_total + 1, max_payload_chars
            )
            if domain == "release_notes" and release_notes and not stored:
                raise ValueError(
                    "The supplied release-notes document contains no changes"
                )
            rows_total += stored
            if stored:
                domain_counts[domain] = stored
            if domain != "release_notes":
                versions_seen.update(counts)
            con.commit()
        _finalize_docs_db(con)

    db_bytes = db_path.stat().st_size
    zst_bytes = _pack_zstd(db_path, out_zst)
    if not keep_db:
        db_path.unlink(missing_ok=True)
    return BuildStats(
        rows_total=rows_total,
        domain_counts=dict(domain_counts),
        versions_seen=dict(versions_seen),
        raw_input_bytes=raw_input_bytes,
        db_bytes=db_bytes,
        zst_bytes=zst_bytes,
        db_path=str(db_path),
        zst_path=str(out_zst),
    )


def _resolve_help_jsonl_dir(args: argparse.Namespace) -> Path:
    from onec_help.knowledge.help_structured import build_structured_api_snapshot

    if args.help_jsonl_dir:
        p = Path(args.help_jsonl_dir).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"help-jsonl-dir does not exist: {p}")
        return p

    if not args.hbk_base:
        raise ValueError(
            "Either --help-jsonl-dir or --hbk-base is required for mode=help."
        )

    hbk_base = Path(args.hbk_base).expanduser().resolve()
    if not hbk_base.is_dir():
        raise FileNotFoundError(f"hbk-base does not exist: {hbk_base}")

    work_dir = Path(args.work_dir).expanduser().resolve()
    unpacked_dir = work_dir / "unpacked"
    jsonl_dir = work_dir / "help_structured"
    unpacked_dir.mkdir(parents=True, exist_ok=True)
    jsonl_dir.mkdir(parents=True, exist_ok=True)

    if args.platform:
        sources = _resolve_requested_hbk_sources(hbk_base, list(args.platform))
        if not sources:
            raise FileNotFoundError(
                "None of the requested platform versions were found under "
                f"{hbk_base}: {', '.join(args.platform)}"
            )
    else:
        sources = _discover_hbk_sources(hbk_base)
    langs = parse_languages_env(args.languages)
    if not collect_hbk_tasks(
        [(Path(path).expanduser().resolve(), version) for path, version in sources],
        langs,
    ):
        source_list = ", ".join(f"{version}:{path}" for path, version in sources)
        raise FileNotFoundError(
            f"No .hbk files found for requested help sources: {source_list}"
        )

    run_unpack_sync(
        source_dirs_with_versions=sources,
        output_dir=unpacked_dir,
        languages=langs,
        max_workers=max(1, int(args.unpack_workers)),
        verbose=not args.quiet,
    )
    build_structured_api_snapshot(output_dir=jsonl_dir, unpacked_dir=unpacked_dir)
    return jsonl_dir


def _resolve_metadata_snapshot_dirs(args: argparse.Namespace) -> list[Path]:
    from onec_help.knowledge.kd2_metadata import (
        _is_kd2_xml,
        crawl_kd2_xml,
        find_kd2_xml_exports,
        is_kd2_snapshot_dir,
        is_kd2_snapshot_root,
        list_kd2_snapshot_dirs,
        snapshot_dir_for_xml,
        write_kd2_snapshot,
    )
    from onec_help.metadata_index import (
        build_snapshot_from_config_source,
        find_config_roots,
        get_config_source_info,
        is_config_source_root,
        source_identity_stem,
    )

    if args.metadata_jsonl_dir:
        base = Path(args.metadata_jsonl_dir).expanduser().resolve()
        manifest_path = base / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if str(manifest.get("format") or "").startswith(
                    "onec_config_snapshot_"
                ):
                    return [base]
            except (OSError, ValueError, TypeError):
                pass
        if is_kd2_snapshot_dir(base):
            return [base]
        if is_kd2_snapshot_root(base):
            return list_kd2_snapshot_dirs(base)
        raise FileNotFoundError(
            f"metadata-jsonl-dir is not a snapshot dir/root: {base}"
        )

    if args.config_source:
        source = Path(args.config_source).expanduser().resolve()
        if not source.exists():
            raise FileNotFoundError(f"config-source does not exist: {source}")
        config_roots = (
            [source] if is_config_source_root(source) else find_config_roots(source)
        )
        if not config_roots:
            raise FileNotFoundError(
                f"No Configuration.xml roots found in config-source: {source}"
            )
        output_root = (
            Path(args.work_dir).expanduser().resolve() / "config_metadata_snapshot"
        )
        output_root.mkdir(parents=True, exist_ok=True)
        out_dirs: list[Path] = []
        infos = [get_config_source_info(config_root) for config_root in config_roots]
        counts: dict[str, int] = {}
        for info in infos:
            base_name = source_identity_stem(info)
            counts[base_name] = counts.get(base_name, 0) + 1
        used: set[str] = set()
        for idx, info in enumerate(infos, start=1):
            target_name = source_identity_stem(info)
            if counts[target_name] > 1:
                suffix = (
                    re.sub(r"[^\w.-]+", "-", Path(info.source_root).name.lower()).strip(
                        "._-"
                    )
                    or f"root-{idx}"
                )
                target_name = f"{target_name}.{suffix}"
                if target_name in used:
                    target_name = f"{target_name}.{idx}"
            used.add(target_name)
            out_dir = output_root / target_name.lower()
            out_dirs.append(
                build_snapshot_from_config_source(Path(info.source_root), out_dir)
            )
        return out_dirs

    if not args.metadata_source:
        raise ValueError(
            "Either --metadata-jsonl-dir, --config-source, or --metadata-source is required for mode=metadata."
        )

    source = Path(args.metadata_source).expanduser().resolve()
    if not source.exists():
        raise FileNotFoundError(f"metadata-source does not exist: {source}")

    if is_kd2_snapshot_dir(source):
        return [source]
    if is_kd2_snapshot_root(source):
        return list_kd2_snapshot_dirs(source)

    xml_files: list[Path] = []
    if source.is_file() and _is_kd2_xml(source):
        xml_files = [source]
    elif source.is_dir():
        xml_files = find_kd2_xml_exports(source)
    if not xml_files:
        raise FileNotFoundError(
            f"No KD2 XML exports found in metadata-source: {source}"
        )

    output_root = Path(args.work_dir).expanduser().resolve() / "metadata_snapshot"
    output_root.mkdir(parents=True, exist_ok=True)
    out_dirs: list[Path] = []
    for xml_path in xml_files:
        crawl = crawl_kd2_xml(xml_path)
        out_dir = snapshot_dir_for_xml(output_root, xml_path)
        write_kd2_snapshot(crawl, out_dir)
        out_dirs.append(out_dir)
    return out_dirs


def _metadata_payload_object(row: dict[str, Any], max_payload_chars: int) -> str:
    parts = [
        _compact_text(row.get("object_type"), max_chars=max_payload_chars),
        _compact_text(row.get("name"), max_chars=max_payload_chars),
        _compact_text(row.get("full_name"), max_chars=max_payload_chars),
        _compact_text(row.get("path"), max_chars=max_payload_chars),
    ]
    return _compact_text(" ".join(p for p in parts if p), max_chars=max_payload_chars)


def _metadata_payload_field(row: dict[str, Any], max_payload_chars: int) -> str:
    field_name = str(row.get("name") or row.get("field_name") or "").strip()
    parts = [
        _compact_text(row.get("object_id"), max_chars=max_payload_chars),
        _compact_text(row.get("object_name"), max_chars=max_payload_chars),
        _compact_text(field_name, max_chars=max_payload_chars),
        _compact_text(row.get("synonym"), max_chars=max_payload_chars),
        _compact_text(
            row.get("kind") or row.get("field_kind"), max_chars=max_payload_chars
        ),
        _compact_text(
            row.get("group") or row.get("group_name"), max_chars=max_payload_chars
        ),
        _compact_text(row.get("tabular_section"), max_chars=max_payload_chars),
        _compact_text(
            row.get("type") or row.get("type_presentation"), max_chars=max_payload_chars
        ),
        _compact_text(row.get("defined_type"), max_chars=max_payload_chars),
        _compact_text(row.get("constant_bsl_hint"), max_chars=max_payload_chars),
    ]
    return _compact_text(" ".join(p for p in parts if p), max_chars=max_payload_chars)


def _metadata_field_identity(row: dict[str, Any]) -> tuple[str, str]:
    field_name = str(row.get("name") or row.get("field_name") or "").strip()
    object_id = str(row.get("object_id") or "").strip()
    group_name = str(row.get("group") or row.get("group_name") or "").strip()
    tabular_section = str(row.get("tabular_section") or "").strip()
    form_name = str(row.get("form_name") or "").strip()

    if group_name == "tabular_sections":
        topic_path = (
            f"{object_id}.{field_name}" if object_id and field_name else object_id
        )
        return field_name, topic_path

    if group_name == "tabular_section_requisites":
        display_name = (
            f"{tabular_section}.{field_name}"
            if tabular_section and field_name
            else field_name
        )
        topic_parts = [
            part for part in (object_id, tabular_section, field_name) if part
        ]
        return display_name, ".".join(topic_parts)

    if group_name in {"form_attributes", "form_commands"}:
        display_parts = [part for part in (form_name, field_name) if part]
        display_name = ".".join(display_parts) if display_parts else field_name
        topic_parts = [
            part for part in (object_id, "Forms", form_name, field_name) if part
        ]
        return display_name, ".".join(topic_parts)

    topic_path = f"{object_id}.{field_name}" if object_id and field_name else object_id
    return field_name, topic_path


def _build_metadata_jsonl(
    snapshot_dirs: list[Path],
    db_path: Path,
    out_zst: Path,
    selected_config_versions: set[str],
    max_payload_chars: int,
    keep_db: bool,
) -> BuildStats:
    con = _create_docs_db(db_path)
    cur = con.cursor()

    domain_counts: Counter[str] = Counter()
    versions_seen: Counter[str] = Counter()
    rows_total = 0
    raw_input_bytes = 0

    for snapshot_dir in snapshot_dirs:
        manifest_path = snapshot_dir / "manifest.json"
        objects_path = snapshot_dir / "objects.jsonl"
        fields_path = snapshot_dir / "fields.jsonl"
        if not (
            manifest_path.is_file() and objects_path.is_file() and fields_path.is_file()
        ):
            continue

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        cfg_version = str(manifest.get("config_version") or "0.0.0.0").strip()
        if selected_config_versions and cfg_version not in selected_config_versions:
            continue

        raw_input_bytes += (
            manifest_path.stat().st_size
            + objects_path.stat().st_size
            + fields_path.stat().st_size
        )

        for row in _jsonl_iter(objects_path):
            payload = _metadata_payload_object(row, max_payload_chars=max_payload_chars)
            name = _name_from_row(row)
            topic_path = str(row.get("path") or row.get("id") or "").strip()
            cur.execute(
                """
                INSERT INTO docs(domain, name, topic_path, version, versions_json, payload, record_json)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "metadata_objects",
                    name,
                    topic_path,
                    cfg_version,
                    json.dumps([cfg_version], ensure_ascii=False),
                    payload,
                    json.dumps(row, ensure_ascii=False),
                ),
            )
            rows_total += 1
            domain_counts["metadata_objects"] += 1
            versions_seen[cfg_version] += 1

        for row in _jsonl_iter(fields_path):
            payload = _metadata_payload_field(row, max_payload_chars=max_payload_chars)
            name, topic_path = _metadata_field_identity(row)
            cur.execute(
                """
                INSERT INTO docs(domain, name, topic_path, version, versions_json, payload, record_json)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "metadata_fields",
                    name,
                    topic_path,
                    cfg_version,
                    json.dumps([cfg_version], ensure_ascii=False),
                    payload,
                    json.dumps(row, ensure_ascii=False),
                ),
            )
            rows_total += 1
            domain_counts["metadata_fields"] += 1
            versions_seen[cfg_version] += 1
        con.commit()

    _finalize_docs_db(con)
    con.close()

    db_bytes = db_path.stat().st_size
    zst_bytes = _pack_zstd(db_path, out_zst)
    if not keep_db:
        db_path.unlink(missing_ok=True)

    return BuildStats(
        rows_total=rows_total,
        domain_counts=dict(domain_counts),
        versions_seen=dict(versions_seen),
        raw_input_bytes=raw_input_bytes,
        db_bytes=db_bytes,
        zst_bytes=zst_bytes,
        db_path=str(db_path),
        zst_path=str(out_zst),
    )


def _build_standards_markdown(
    standards_dir: Path,
    db_path: Path,
    out_zst: Path,
    standards_version: str,
    max_payload_chars: int,
    keep_db: bool,
) -> BuildStats:
    con = _create_docs_db(db_path)
    cur = con.cursor()

    domain_counts: Counter[str] = Counter()
    versions_seen: Counter[str] = Counter()
    rows_total = 0
    raw_input_bytes = 0

    for md_file in _iter_markdown_files(standards_dir):
        try:
            raw = md_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        content = raw.strip()
        if not content:
            continue
        raw_input_bytes += md_file.stat().st_size
        rel = str(md_file.relative_to(standards_dir)).replace("\\", "/")
        title, desc = _extract_md_title_description(
            content, fallback_title=md_file.stem
        )
        payload = _compact_text(
            " ".join(
                p
                for p in (
                    _compact_text(desc, max_chars=max_payload_chars),
                    _compact_text(content, max_chars=max_payload_chars),
                )
                if p
            ),
            max_chars=max_payload_chars,
        )
        cur.execute(
            """
            INSERT INTO docs(domain, name, topic_path, version, versions_json, payload, record_json)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "standards",
                title,
                rel,
                standards_version,
                json.dumps([standards_version], ensure_ascii=False),
                payload,
                json.dumps({"description": desc, "text": content}, ensure_ascii=False),
            ),
        )
        rows_total += 1
        domain_counts["standards"] += 1
        versions_seen[standards_version] += 1
    con.commit()

    _finalize_docs_db(con)
    con.close()

    db_bytes = db_path.stat().st_size
    zst_bytes = _pack_zstd(db_path, out_zst)
    if not keep_db:
        db_path.unlink(missing_ok=True)

    return BuildStats(
        rows_total=rows_total,
        domain_counts=dict(domain_counts),
        versions_seen=dict(versions_seen),
        raw_input_bytes=raw_input_bytes,
        db_bytes=db_bytes,
        zst_bytes=zst_bytes,
        db_path=str(db_path),
        zst_path=str(out_zst),
    )


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    _ensure_parent(path)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _print_stats(title: str, stats: BuildStats) -> None:
    print(f"{title}: rows={stats.rows_total}")
    print(f"  input={stats.raw_input_bytes / 1024 / 1024:.1f} MB")
    print(f"  db={stats.db_bytes / 1024 / 1024:.1f} MB ({stats.db_path})")
    print(f"  archive={stats.zst_bytes / 1024 / 1024:.1f} MiB ({stats.zst_path})")
    if stats.domain_counts:
        print(f"  domains={stats.domain_counts}")
    if stats.versions_seen:
        print(f"  versions={dict(sorted(stats.versions_seen.items()))}")


def _run_help(args: argparse.Namespace) -> None:
    out_vfs = getattr(args, "out_vfs", None)
    if out_vfs:
        if not out_vfs.name.endswith(VFS_SUFFIX):
            raise ValueError(f"--out-vfs requires the {VFS_SUFFIX} suffix")
        if out_vfs.expanduser().resolve() == Path(args.db_path).expanduser().resolve():
            raise ValueError("--out-vfs and --db-path must refer to different files")
        args.out_zst = str(out_vfs)
    elif str(getattr(args, "out_zst", "")).endswith(VFS_SUFFIX):
        raise ValueError(f"Use --out-vfs to build a {VFS_SUFFIX} file")
    t0 = time.time()
    args.source_snapshot = (
        help_source_snapshot(
            Path(args.hbk_base).expanduser().resolve(),
            list(args.platform),
            args.languages,
        )
        if args.hbk_base and not args.help_jsonl_dir
        else None
    )
    with tempfile.TemporaryDirectory(prefix="onec-help-") as scratch:
        build_args = argparse.Namespace(**vars(args))
        build_args.work_dir = scratch
        print(
            "Platform help: extracting and parsing source...",
            file=sys.stderr,
            flush=True,
        )
        base_pack = getattr(args, "base_pack", None)
        build_args.base_db = None
        build_args.base_sha256 = None
        if base_pack:
            source = Path(base_pack).expanduser().resolve(strict=True)
            build_args.base_sha256 = _file_sha256(source)
            if source.suffix == ".zst":
                build_args.base_db = Path(scratch) / "base.db"
                extract_once(source, build_args.base_db)
            else:
                build_args.base_db = source
        if args.help_jsonl_dir or args.hbk_base or not base_pack:
            jsonl_dir = _resolve_help_jsonl_dir(build_args)
        else:
            jsonl_dir = None
        destination_db = Path(args.db_path).expanduser().resolve()
        destination_db.parent.mkdir(parents=True, exist_ok=True)
        # All unfinished database files belong to this invocation, including failures.
        with tempfile.TemporaryDirectory(
            prefix=".onec-build-", dir=destination_db.parent
        ) as staging:
            build_args.db_path = str(Path(staging) / "help.db")
            build_args.manifest = str(Path(staging) / "manifest.json")
            print(
                "Platform help: indexing and compressing...",
                file=sys.stderr,
                flush=True,
            )
            _finish_help(build_args, jsonl_dir, t0)
            manifest = json.loads(Path(build_args.manifest).read_text())
            manifest["stats"]["db_path"] = _path_for_manifest(destination_db)
            if args.keep_db:
                os.replace(build_args.db_path, destination_db)
            else:
                destination_db.unlink(missing_ok=True)
            _write_manifest(Path(args.manifest).expanduser().resolve(), manifest)


def _finish_help(args: argparse.Namespace, jsonl_dir: Path | None, t0: float) -> None:
    versions = set(args.platform or [])
    release_notes = getattr(args, "release_notes", None)
    notes_input = (
        (Path(release_notes[0]).expanduser().resolve(strict=True), release_notes[1])
        if release_notes
        else None
    )
    stats = _build_help_jsonl(
        jsonl_dir=jsonl_dir,
        db_path=Path(args.db_path).expanduser().resolve(),
        out_zst=Path(args.out_zst).expanduser().resolve(),
        selected_versions=versions,
        max_payload_chars=max(200, int(args.max_payload_chars)),
        keep_db=bool(args.keep_db),
        base_db=args.base_db,
        release_notes=notes_input,
    )
    manifest = {
        "kind": "help",
        "schema_version": 2,
        "archive_format": "zstd_seekable_vfs" if getattr(args, "out_vfs", None) else "zstd",
        "source_snapshot": args.source_snapshot,
        "created_at": _now_iso(),
        "duration_sec": round(time.time() - t0, 3),
        "source_jsonl_dir": str(jsonl_dir) if jsonl_dir else None,
        "source_jsonl_dir_manifest": _path_for_manifest(jsonl_dir)
        if jsonl_dir
        else None,
        "base_pack_sha256": args.base_sha256,
        "release_notes_source": {
            "url": notes_input[1],
            "sha256": _file_sha256(notes_input[0]),
        }
        if notes_input
        else None,
        "selected_platforms": sorted(list(versions)),
        "stats": {
            "rows_total": stats.rows_total,
            "domain_counts": stats.domain_counts,
            "versions_seen": stats.versions_seen,
            "raw_input_bytes": stats.raw_input_bytes,
            "db_bytes": stats.db_bytes,
            "zst_bytes": stats.zst_bytes,
            "db_path": _path_for_manifest(stats.db_path),
            "zst_path": _path_for_manifest(stats.zst_path),
        },
    }
    manifest["stats"]["archive_path"] = _path_for_manifest(stats.zst_path)
    manifest["stats"]["archive_bytes"] = stats.zst_bytes
    if getattr(args, "out_vfs", None):
        del manifest["stats"]["zst_path"], manifest["stats"]["zst_bytes"]
    _write_manifest(Path(args.manifest).expanduser().resolve(), manifest)
    _print_stats("help kb built", stats)


def _run_metadata(args: argparse.Namespace) -> None:
    t0 = time.time()
    snapshot_dirs = _resolve_metadata_snapshot_dirs(args)
    cfg_versions = set(args.config_version or [])
    stats = _build_metadata_jsonl(
        snapshot_dirs=snapshot_dirs,
        db_path=Path(args.db_path).expanduser().resolve(),
        out_zst=Path(args.out_zst).expanduser().resolve(),
        selected_config_versions=cfg_versions,
        max_payload_chars=max(200, int(args.max_payload_chars)),
        keep_db=bool(args.keep_db),
    )
    manifest = {
        "kind": "metadata",
        "schema_version": 2,
        "created_at": _now_iso(),
        "duration_sec": round(time.time() - t0, 3),
        "snapshot_dirs": [str(p) for p in snapshot_dirs],
        "snapshot_dirs_manifest": [_path_for_manifest(p) for p in snapshot_dirs],
        "selected_config_versions": sorted(list(cfg_versions)),
        "stats": {
            "rows_total": stats.rows_total,
            "domain_counts": stats.domain_counts,
            "versions_seen": stats.versions_seen,
            "raw_input_bytes": stats.raw_input_bytes,
            "db_bytes": stats.db_bytes,
            "zst_bytes": stats.zst_bytes,
            "db_path": _path_for_manifest(stats.db_path),
            "zst_path": _path_for_manifest(stats.zst_path),
        },
    }
    _write_manifest(Path(args.manifest).expanduser().resolve(), manifest)
    _print_stats("metadata kb built", stats)


def _run_standards(args: argparse.Namespace) -> None:
    t0 = time.time()
    if not args.standards_dir:
        raise ValueError("--standards-dir is required for mode=standards.")
    standards_dir = Path(args.standards_dir).expanduser().resolve()
    if not standards_dir.is_dir():
        raise FileNotFoundError(f"standards-dir does not exist: {standards_dir}")
    stats = _build_standards_markdown(
        standards_dir=standards_dir,
        db_path=Path(args.db_path).expanduser().resolve(),
        out_zst=Path(args.out_zst).expanduser().resolve(),
        standards_version=str(args.standards_version or "its-v8std"),
        max_payload_chars=max(200, int(args.max_payload_chars)),
        keep_db=bool(args.keep_db),
    )
    if stats.rows_total <= 0:
        raise ValueError(
            f"No standards rows were built from standards-dir: {standards_dir}"
        )
    manifest = {
        "kind": "standards",
        "schema_version": 2,
        "created_at": _now_iso(),
        "duration_sec": round(time.time() - t0, 3),
        "source_standards_dir": str(standards_dir),
        "source_standards_dir_manifest": _path_for_manifest(standards_dir),
        "standards_version": str(args.standards_version or "its-v8std"),
        "stats": {
            "rows_total": stats.rows_total,
            "domain_counts": stats.domain_counts,
            "versions_seen": stats.versions_seen,
            "raw_input_bytes": stats.raw_input_bytes,
            "db_bytes": stats.db_bytes,
            "zst_bytes": stats.zst_bytes,
            "db_path": _path_for_manifest(stats.db_path),
            "zst_path": _path_for_manifest(stats.zst_path),
        },
    }
    _write_manifest(Path(args.manifest).expanduser().resolve(), manifest)
    _print_stats("standards kb built", stats)


def _run_all(args: argparse.Namespace) -> None:
    help_ns = argparse.Namespace(**vars(args))
    help_ns.mode = "help"
    help_ns.db_path = args.help_db_path
    help_ns.out_zst = args.help_out_zst
    help_ns.manifest = args.help_manifest
    _run_help(help_ns)

    metadata_ns = argparse.Namespace(**vars(args))
    metadata_ns.mode = "metadata"
    metadata_ns.db_path = args.metadata_db_path
    metadata_ns.out_zst = args.metadata_out_zst
    metadata_ns.manifest = args.metadata_manifest
    _run_metadata(metadata_ns)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Build compact local KB packs for 1C agent skills."
    )
    sub = p.add_subparsers(dest="mode", required=True)

    def add_common_help_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--help-jsonl-dir",
            type=str,
            default=None,
            help="Use existing help JSONL dir (api_*.jsonl) as input.",
        )
        sp.add_argument(
            "--base-pack", type=str,
            help="Reuse an existing schema-2 help pack (.db, .db.zst, or .db.zsvfs).",
        )
        sp.add_argument(
            "--release-notes", nargs=2, metavar=("HTML", "URL"),
            help="Replace the release-notes layer from local vendor HTML and its source URL.",
        )
        sp.add_argument(
            "--hbk-base",
            type=str,
            default=None,
            help="Path to platform root, exact version dir, or version/bin dir with .hbk files (used when help-jsonl-dir is not provided).",
        )
        sp.add_argument(
            "--languages",
            type=str,
            default="ru",
            help="Languages for unpack-sync when hbk-base is used (default: ru).",
        )
        sp.add_argument(
            "--platform",
            action="append",
            default=[],
            help="Include only these platform versions; repeat flag for multiple versions.",
        )
        sp.add_argument(
            "--unpack-workers",
            type=int,
            default=4,
            help="Workers for unpack-sync when hbk-base is used (default: 4).",
        )
        sp.add_argument(
            "--quiet",
            action="store_true",
            help="Less output during unpack/build steps.",
        )

    def add_common_metadata_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--metadata-jsonl-dir",
            type=str,
            default=None,
            help="Use existing metadata snapshot dir/root as input.",
        )
        sp.add_argument(
            "--config-source",
            type=str,
            default=None,
            help="Primary source-first mode: ConfigDump root/parent with Configuration.xml.",
        )
        sp.add_argument(
            "--metadata-source",
            type=str,
            default=None,
            help="Optional fallback/import mode: metadata XML export file/dir OR snapshot dir/root.",
        )
        sp.add_argument(
            "--config-version",
            action="append",
            default=[],
            help="Include only these config versions; repeat flag for multiple versions.",
        )

    def add_common_standards_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--standards-dir",
            type=str,
            default=None,
            help="Directory with ITS v8std markdown files.",
        )
        sp.add_argument(
            "--standards-version",
            type=str,
            default="its-v8std",
            help="Version label stored in standards pack rows (default: its-v8std).",
        )

    def add_common_build_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--work-dir",
            type=str,
            default="build/kb_work",
            help="Work directory for intermediate unpack/snapshot files.",
        )
        sp.add_argument(
            "--max-payload-chars",
            type=int,
            default=3000,
            help="Max chars for compact payload text stored in DB.",
        )
        sp.add_argument(
            "--keep-db",
            action="store_true",
            default=True,
            help="Keep plain .db file after zstd pack (default: true).",
        )
        sp.add_argument(
            "--no-keep-db",
            dest="keep_db",
            action="store_false",
            help="Remove plain .db file after zstd pack.",
        )

    p_help = sub.add_parser("help", help="Build help KB pack (HBK/JSONL -> kb.db.zst)")
    add_common_help_flags(p_help)
    add_common_build_flags(p_help)
    p_help.add_argument("--db-path", type=str, default="build/kb.db")
    help_output = p_help.add_mutually_exclusive_group()
    help_output.add_argument("--out-zst", type=str, default="artifacts/kb.db.zst")
    help_output.add_argument(
        "--out-vfs", type=Path, help="Build a directly queryable .db.zsvfs pack."
    )
    p_help.add_argument("--manifest", type=str, default="artifacts/kb.manifest.json")
    p_help.set_defaults(func=_run_help)

    p_meta = sub.add_parser(
        "metadata", help="Build metadata KB pack (XML/snapshot -> metadata.kb.db.zst)"
    )
    add_common_metadata_flags(p_meta)
    add_common_build_flags(p_meta)
    p_meta.add_argument("--db-path", type=str, default="build/metadata.kb.db")
    p_meta.add_argument("--out-zst", type=str, default="artifacts/metadata.kb.db.zst")
    p_meta.add_argument(
        "--manifest", type=str, default="artifacts/metadata.kb.manifest.json"
    )
    p_meta.set_defaults(func=_run_metadata)

    p_std = sub.add_parser(
        "standards",
        help="Build ITS standards KB pack (markdown -> standards.kb.db.zst)",
    )
    add_common_standards_flags(p_std)
    add_common_build_flags(p_std)
    p_std.add_argument("--db-path", type=str, default="build/standards.kb.db")
    p_std.add_argument("--out-zst", type=str, default="artifacts/standards.kb.db.zst")
    p_std.add_argument(
        "--manifest", type=str, default="artifacts/standards.kb.manifest.json"
    )
    p_std.set_defaults(func=_run_standards)

    p_all = sub.add_parser("all", help="Build both help and metadata packs")
    add_common_help_flags(p_all)
    add_common_metadata_flags(p_all)
    add_common_build_flags(p_all)
    p_all.add_argument("--help-db-path", type=str, default="build/kb.db")
    all_help_output = p_all.add_mutually_exclusive_group()
    all_help_output.add_argument("--help-out-zst", type=str, default="artifacts/kb.db.zst")
    all_help_output.add_argument(
        "--out-vfs", type=Path, help="Build the help layer as a directly queryable .db.zsvfs pack."
    )
    p_all.add_argument(
        "--help-manifest", type=str, default="artifacts/kb.manifest.json"
    )
    p_all.add_argument("--metadata-db-path", type=str, default="build/metadata.kb.db")
    p_all.add_argument(
        "--metadata-out-zst", type=str, default="artifacts/metadata.kb.db.zst"
    )
    p_all.add_argument(
        "--metadata-manifest", type=str, default="artifacts/metadata.kb.manifest.json"
    )
    p_all.set_defaults(func=_run_all)

    return p


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    try:
        args.func(args)
        return 0
    except subprocess.CalledProcessError as e:
        print(f"Error: command failed: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # pragma: no cover - defensive
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
