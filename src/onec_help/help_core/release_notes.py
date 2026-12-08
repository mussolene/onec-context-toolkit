"""Read versioned changes from the 1C platform release notes HTML."""

import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

_VERSION_HEADING = re.compile(r"Версия\s+(\d+\.\d+\.\d+(?:\.\d+)?)", re.IGNORECASE)
_HEADINGS = tuple(f"h{level}" for level in range(1, 7))
_COLUMNS = {
    "функциональность": "title",
    "как стало": "after",
    "как было": "before",
    "результат изменения": "effect",
    "что переименовано": "title",
    "старое наименование": "before",
    "новое наименование": "after",
}
_BLOCKS = {"br", "li", "p", "ul", "ol"}


def _version(value: str) -> str:
    match = _VERSION_HEADING.fullmatch(value)
    return match.group(1) if match else ""


def _text(node: Tag) -> str:
    parts = []
    for child in node.descendants:
        if isinstance(child, NavigableString) and not isinstance(child, Comment):
            parts.append(str(child))
        elif isinstance(child, Tag) and child.name in _BLOCKS:
            parts.append("\n")
    lines = (" ".join(line.split()) for line in "".join(parts).splitlines())
    return "\n".join(filter(None, lines))


def _links(node: Tag, source_url: str) -> list[str]:
    urls = []
    for anchor in node.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href == "#":
            continue
        url = urljoin(source_url, href)
        if urlsplit(url).scheme in {"http", "https"} and url not in urls:
            urls.append(url)
    return urls


def _anchor(node: Tag) -> str:
    anchored = node.find("a", attrs={"name": True}) or node.find(id=True)
    return node.get("id", "") or (
        anchored.get("name") or anchored.get("id", "") if anchored else ""
    )


def _navigation(node: Tag, text: str) -> bool:
    links = node.find_all("a", href=True)
    return (
        bool(links)
        and all(link["href"].startswith("#") for link in links)
        and (
            "".join(text.split())
            == "".join("".join(_text(link).split()) for link in links)
        )
    )


def _entry(
    fields: dict[str, str],
    version: str,
    section: str,
    source_url: str,
    anchor: str,
    links: list[str],
    *,
    anchored_row: bool = False,
) -> dict:
    fingerprint = hashlib.sha256(
        json.dumps((section, fields), ensure_ascii=False, sort_keys=True).encode(
            "utf-8"
        )
    ).hexdigest()
    return {
        "title": fields["title"],
        "version": version,
        "language": "ru",
        "topic_path": f"release-notes/{version}/{anchor if anchor and anchored_row else fingerprint}",
        "section": section,
        "source_url": source_url,
        "url": f"{source_url}#{anchor}" if anchor else source_url,
        "before": fields.get("before", ""),
        "after": fields.get("after", ""),
        "effect": fields.get("effect", ""),
        "note": fields.get("note", ""),
        "links": list(dict.fromkeys(links)),
        "text": "\n".join(filter(None, (section, *fields.values()))),
    }


def _table_entries(
    table: Tag, version: str, section: str, source_url: str
) -> Iterator[dict]:
    rows = (row for row in table.find_all("tr") if row.find_parent("table") is table)
    headings = next(rows, None)
    if headings is None:
        return
    columns = tuple(
        _COLUMNS.get(_text(cell).casefold())
        for cell in headings.find_all(["th", "td"], recursive=False)
    )
    if set(columns) not in (
        {"title", "after", "before", "effect"},
        {"title", "after", "before"},
    ):
        return
    fields: dict[str, str] = {}
    links: list[str] = []
    anchor = ""
    entry_version = version
    for row in rows:
        cells = row.find_all("td", recursive=False)
        if (
            len(cells) == 2
            and not _text(cells[0])
            and cells[1].get("colspan") == str(len(columns) - 1)
        ):
            if fields:
                note = _text(cells[1])
                fields["note"] = "\n".join(filter(None, (fields.get("note"), note)))
                links.extend(_links(cells[1], source_url))
            continue
        if len(cells) != len(columns):
            continue
        if fields:
            yield _entry(
                fields,
                entry_version,
                section,
                source_url,
                anchor,
                links,
                anchored_row=True,
            )
        fields = {key: _text(cell) for key, cell in zip(columns, cells)}
        if not any(fields.values()):
            fields = {}
            continue
        fields["title"] = fields["title"] or section or f"Версия {version}"
        row_version = _version(row.get("title", "").strip())
        if row_version and not (
            row_version == version
            or row_version.startswith(version + ".")
            or version.startswith(row_version + ".")
        ):
            raise ValueError(
                f"Release notes row version {row_version} conflicts with its section {version}"
            )
        entry_version = max(version, row_version, key=len)
        links = _links(row, source_url)
        anchor = _anchor(row)
    if fields:
        yield _entry(
            fields, entry_version, section, source_url, anchor, links, anchored_row=True
        )


def iter_release_notes(html_path: Path, source_url: str) -> Iterator[dict]:
    """Yield source rows and prose sections with versions explicitly stated in the HTML."""
    source_url = urldefrag(source_url)[0]
    parsed = urlsplit(source_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Release notes require an absolute HTTP or HTTPS source URL")
    soup = BeautifulSoup(html_path.read_bytes(), "html.parser")
    outline: dict[int, tuple[str, str]] = {}
    version = ""
    section = ""
    section_anchor = ""
    prose: list[str] = []
    links: list[str] = []
    seen: dict[str, dict] = {}

    def entries() -> Iterator[dict]:
        nonlocal outline, version, section, section_anchor
        for node in soup.find_all((*_HEADINGS, "table", "p", "ol", "ul")):
            if node.find_parent(("table", "p", "ol", "ul")) is not None:
                continue
            if node.name in _HEADINGS or node.name == "table":
                if version and prose:
                    fields = {
                        "title": section or f"Версия {version}",
                        "after": "\n\n".join(prose),
                    }
                    yield _entry(
                        fields, version, section, source_url, section_anchor, links
                    )
                    prose.clear()
                    links.clear()
                if node.name == "table":
                    if version:
                        yield from _table_entries(node, version, section, source_url)
                else:
                    level = int(node.name[1])
                    outline = {
                        depth: value
                        for depth, value in outline.items()
                        if depth < level
                    }
                    section_anchor = _anchor(node)
                    outline[level] = (_text(node), section_anchor)
                    versions = {
                        depth: _version(value[0])
                        for depth, value in outline.items()
                        if _version(value[0])
                    }
                    version = next(reversed(versions.values()), "")
                    section = " > ".join(
                        value[0]
                        for depth, value in outline.items()
                        if version and depth > min(versions) and depth not in versions
                    )
            elif version:
                text = _text(node)
                if text and not _navigation(node, text):
                    prose.append(text)
                    links.extend(_links(node, source_url))
        if version and prose:
            fields = {
                "title": section or f"Версия {version}",
                "after": "\n\n".join(prose),
            }
            yield _entry(fields, version, section, source_url, section_anchor, links)

    for record in entries():
        key = record["topic_path"]
        if key in seen:
            if seen[key] != record:
                raise ValueError(f"Conflicting release notes anchor: {record['url']}")
            continue
        seen[key] = record
        yield record
    if not seen:
        raise ValueError("No versioned release notes found in the supplied HTML")
