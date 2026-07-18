"""Normalize any pdf-extract shape into one uniform view.

The three shapes differ in where the DataCite resource lives (`datacite` in an
ingest bundle, `resource` in a report, the whole object for a bare resource)
and in which members are present (only the ingest bundle carries pages, images
and content). This flattens all of that into a single `View` the renderers can
consume without re-checking the shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def _s(v: Any, default: str = "") -> str:
    return default if v is None else str(v)


@dataclass
class View:
    shape: str
    source_name: str
    # bibliographic
    title: str = "Untitled document"
    subtitles: list[str] = field(default_factory=list)
    creators: list[str] = field(default_factory=list)
    publisher: str = ""
    year: str = ""
    language: str = ""
    identifier: str = ""            # DOI value, if any
    resource_type: str = ""
    dates: list[tuple[str, str]] = field(default_factory=list)   # (type, value)
    alt_ids: list[tuple[str, str]] = field(default_factory=list)  # (type, value)
    descriptions: list[str] = field(default_factory=list)
    # document core (ingest only)
    has_document: bool = False
    page_count: int = 0
    char_count: int = 0
    byte_size: int = 0
    mime_type: str = ""
    content_sha256: str = ""
    text_sha256: str = ""
    scan_score: float | None = None
    text_source: str = ""
    text_quality: dict = field(default_factory=dict)
    # content
    pages: list[dict] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)
    full_text: str = ""
    word_span_count: int = 0
    layout_run_count: int = 0
    # provenance / stamp
    provenance: list[dict] = field(default_factory=list)
    extraction: dict = field(default_factory=dict)

    @property
    def has_pages(self) -> bool:
        return bool(self.pages)

    @property
    def author_line(self) -> str:
        return ", ".join(self.creators) or "Unknown author"


def _resource_of(data: dict, shape: str) -> dict:
    if shape == "docray-ingest":
        return data.get("datacite") or {}
    if shape == "extract-report":
        return data.get("resource") or {}
    return data or {}  # bare datacite-resource


def build_view(data: dict, shape: str, source_name: str) -> View:
    res = _resource_of(data, shape)
    v = View(shape=shape, source_name=source_name)

    titles = res.get("titles") or []
    if titles and isinstance(titles[0], dict):
        v.title = _s(titles[0].get("value"), "Untitled document") or "Untitled document"
    for t in titles[1:]:
        if isinstance(t, dict) and t.get("value"):
            v.subtitles.append(str(t["value"]))

    for c in res.get("creators") or []:
        if isinstance(c, dict) and c.get("name"):
            v.creators.append(str(c["name"]))

    v.publisher = _s(res.get("publisher"))
    v.year = _s(res.get("publication_year"))
    v.language = _s(res.get("language"))

    ident = res.get("identifier") or {}
    if isinstance(ident, dict):
        v.identifier = _s(ident.get("value"))

    rt = res.get("resource_type") or {}
    if isinstance(rt, dict):
        v.resource_type = _s(rt.get("general") or rt.get("value"))

    for d in res.get("dates") or []:
        if isinstance(d, dict):
            v.dates.append((_s(d.get("date_type")), _s(d.get("value"))))
    for a in res.get("alternate_identifiers") or []:
        if isinstance(a, dict):
            v.alt_ids.append((_s(a.get("alternate_identifier_type")), _s(a.get("value"))))
    for d in res.get("descriptions") or []:
        if isinstance(d, dict) and d.get("value"):
            v.descriptions.append(str(d["value"]))

    v.provenance = [p for p in (data.get("provenance") or []) if isinstance(p, dict)]

    if shape == "docray-ingest":
        doc = data.get("document") or {}
        v.has_document = True
        v.page_count = int(doc.get("page_count") or 0)
        v.char_count = int(doc.get("char_count") or 0)
        v.byte_size = int(doc.get("byte_size") or 0)
        v.mime_type = _s(doc.get("mime_type"))
        v.content_sha256 = _s(doc.get("content_sha256"))
        v.text_sha256 = _s(doc.get("text_sha256"))
        if isinstance(doc.get("scan_score"), (int, float)):
            v.scan_score = float(doc["scan_score"])
        v.text_quality = doc.get("text_quality") or {}
        v.text_source = _s(data.get("text_source"))
        v.pages = [p for p in (data.get("pages") or []) if isinstance(p, dict)]
        v.images = [im for im in (data.get("images") or []) if isinstance(im, dict)]
        v.full_text = _s((data.get("content") or {}).get("full_text"))
        v.word_span_count = len(data.get("word_spans") or [])
        v.layout_run_count = len(data.get("layout_runs") or [])
        v.extraction = data.get("extraction") or {}

    return v
