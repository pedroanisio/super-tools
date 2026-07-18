"""Catalog schema + loader for spec-vendor.

A *catalog* is a JSON document describing a set of downloadable specifications,
grouped by adapter. It is pure data — the tool ships no knowledge of any
particular project's specs; the caller points `--catalog` at their own file.

Schema (informally)::

    {
      "adapters": [
        {
          "key": "epub",                # required, unique, [a-z0-9-] slug
          "name": "EPUB",               # required, human label
          "spec_version": "3.3",        # required
          "base_url": "https://.../",   # optional; prefix for file `path` entries
          "files": [                    # one of files / no_spec_* is required
            { "url": "https://...",     # absolute URL, OR
              "path": "sub/page.html",  #   path joined onto the adapter base_url
              "filename": "page.html",  # optional; derived from url/path if absent
              "description": "...",      # optional
              "fallback_urls": [ ... ], # optional; tried in order if primary fails
              "markers": ["EPUB 3.3"],  # optional; strings that MUST appear in the
                                        #   fetched text, else the file is refused
              "derive": "markdown" }    # optional; null | "markdown"
          ]
        },
        {
          "key": "typescript",
          "name": "TypeScript",
          "spec_version": "5.7",
          "no_spec_reason": "...",              # marks a "no formal spec" adapter;
          "no_spec_closest_reference": "..."    # the tool writes a _NO_SPEC.md stub
        }
      ]
    }

Every file entry carries exactly one of `url` (absolute) or `path` (relative,
joined onto the adapter's `base_url`). `filename` defaults to the URL-decoded
last path segment and must be a plain name — no directory separators and no
leading underscore (which is reserved for the tool's own `_meta.json` /
`_NO_SPEC.md`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

DERIVE_KINDS = (None, "markdown")


class CatalogError(ValueError):
    """A catalog file is missing, malformed, or internally inconsistent."""


@dataclass(frozen=True)
class SpecFile:
    """One downloadable artifact within an adapter's spec bundle."""

    url: str
    filename: str
    description: str = ""
    fallback_urls: tuple[str, ...] = ()
    markers: tuple[str, ...] = ()
    derive: str | None = None  # None | "markdown"


@dataclass(frozen=True)
class AdapterSpec:
    """An adapter's spec, or an explicit "no spec" record."""

    key: str
    name: str
    spec_version: str
    files: tuple[SpecFile, ...] = ()
    no_spec_reason: str | None = None
    no_spec_closest_reference: str | None = None

    @property
    def is_no_spec(self) -> bool:
        return self.no_spec_reason is not None


def _derive_filename(url: str) -> str:
    """Last path segment of a URL, percent-decoded (e.g. %20 -> space)."""
    tail = urlparse(url).path.rsplit("/", 1)[-1]
    return unquote(tail)


def _require(obj: dict, key: str, where: str) -> object:
    if key not in obj:
        raise CatalogError(f"{where}: missing required field {key!r}")
    return obj[key]


def _str_tuple(raw: object, where: str, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise CatalogError(f"{where}: {field!r} must be a list of strings")
    return tuple(raw)


def _parse_file(raw: object, adapter_key: str, base_url: str | None, idx: int) -> SpecFile:
    where = f"adapter {adapter_key!r} file[{idx}]"
    if not isinstance(raw, dict):
        raise CatalogError(f"{where}: expected an object, got {type(raw).__name__}")

    has_url = "url" in raw
    has_path = "path" in raw
    if has_url == has_path:
        raise CatalogError(f"{where}: give exactly one of 'url' or 'path'")

    if has_url:
        url = str(raw["url"])
    else:
        if not base_url:
            raise CatalogError(f"{where}: uses 'path' but the adapter has no 'base_url'")
        url = base_url.rstrip("/") + "/" + str(raw["path"]).lstrip("/")

    filename = str(raw.get("filename") or _derive_filename(url))
    if (
        not filename
        or "/" in filename
        or "\\" in filename
        or filename in (".", "..")
        or filename.startswith("_")
    ):
        raise CatalogError(
            f"{where}: filename {filename!r} must be a plain name "
            "(no path separators; leading underscore is reserved)"
        )

    derive = raw.get("derive")
    if derive not in DERIVE_KINDS:
        raise CatalogError(f"{where}: 'derive' must be one of {DERIVE_KINDS}")

    return SpecFile(
        url=url,
        filename=filename,
        description=str(raw.get("description", "")),
        fallback_urls=_str_tuple(raw.get("fallback_urls"), where, "fallback_urls"),
        markers=_str_tuple(raw.get("markers"), where, "markers"),
        derive=derive,
    )


def _parse_adapter(raw: object, idx: int) -> AdapterSpec:
    where = f"adapters[{idx}]"
    if not isinstance(raw, dict):
        raise CatalogError(f"{where}: expected an object, got {type(raw).__name__}")

    key = str(_require(raw, "key", where))
    name = str(_require(raw, "name", where))
    spec_version = str(_require(raw, "spec_version", where))

    no_spec_reason = raw.get("no_spec_reason")
    files_raw = raw.get("files")

    if no_spec_reason is not None:
        if files_raw:
            raise CatalogError(
                f"adapter {key!r}: a 'no_spec_reason' adapter cannot also list 'files'"
            )
        return AdapterSpec(
            key=key,
            name=name,
            spec_version=spec_version,
            no_spec_reason=str(no_spec_reason),
            no_spec_closest_reference=(
                str(raw["no_spec_closest_reference"])
                if raw.get("no_spec_closest_reference") is not None
                else None
            ),
        )

    if not files_raw:
        raise CatalogError(
            f"adapter {key!r}: must list at least one 'files' entry or set 'no_spec_reason'"
        )
    if not isinstance(files_raw, list):
        raise CatalogError(f"adapter {key!r}: 'files' must be a list")

    base_url = raw.get("base_url")
    base_url = str(base_url) if base_url is not None else None

    files = tuple(_parse_file(f, key, base_url, i) for i, f in enumerate(files_raw))
    seen: set[str] = set()
    for f in files:
        if f.filename in seen:
            raise CatalogError(f"adapter {key!r}: duplicate filename {f.filename!r}")
        seen.add(f.filename)

    return AdapterSpec(key=key, name=name, spec_version=spec_version, files=files)


def load_catalog(path: Path) -> list[AdapterSpec]:
    """Parse and validate a catalog file into a list of AdapterSpec.

    Raises CatalogError on any structural problem (missing file, bad JSON,
    missing fields, ambiguous url/path, duplicate adapter keys or filenames).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CatalogError(f"cannot read catalog {path}: {exc}") from exc

    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CatalogError(f"catalog {path} is not valid JSON: {exc}") from exc

    if not isinstance(doc, dict) or "adapters" not in doc:
        raise CatalogError(
            f"catalog {path}: top level must be an object with an 'adapters' array"
        )
    adapters_raw = doc["adapters"]
    if not isinstance(adapters_raw, list) or not adapters_raw:
        raise CatalogError(f"catalog {path}: 'adapters' must be a non-empty array")

    adapters = [_parse_adapter(a, i) for i, a in enumerate(adapters_raw)]

    seen: set[str] = set()
    for a in adapters:
        if a.key in seen:
            raise CatalogError(f"catalog {path}: duplicate adapter key {a.key!r}")
        seen.add(a.key)

    return adapters
