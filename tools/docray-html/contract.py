"""Schema understanding for pdf-extract outputs.

This is the "understand the schemas" core: it locates the pdf-extract JSON
Schema files, detects which output shape an input is, and validates the input
against the matching schema — reporting concrete, path-anchored violations.

pdf-extract emits three related shapes (see docs/shared/schemas/):
  * extract-report   {resource, provenance}                  (default output)
  * docray-ingest    {document, datacite, content, pages, …} (--ingest bundle)
  * datacite-resource a bare DataCite 4.5 resource            (embedded member)

Schemas are the source of truth. We prefer the repo's live copies and fall
back to the vendored copies shipped next to this file, so the tool still works
outside the repo. If `jsonschema` is importable we use it for full draft-07
rigor; otherwise a focused built-in validator covers the constructs these
particular schemas use (type/required/enum/const/pattern/bounds/items/$ref/
allOf/if-then/dependencies/additionalProperties).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# basename (without .schema.json) -> file name
SCHEMA_FILES = {
    "datacite-resource": "datacite-resource.schema.json",
    "docray-ingest": "docray-ingest.schema.json",
    "extract-report": "extract-report.schema.json",
    "provenance-row": "provenance-row.schema.json",
}

# Top-level shapes a user can hand us, best-match first.
TOP_SHAPES = ("docray-ingest", "extract-report", "datacite-resource")


@dataclass
class Violation:
    path: str
    message: str

    def __str__(self) -> str:
        where = self.path or "<root>"
        return f"{where}: {self.message}"


@dataclass
class Contract:
    """A loaded set of pdf-extract schemas, keyed by file basename."""

    store: dict[str, dict] = field(default_factory=dict)
    source_dir: Path | None = None

    def schema(self, name: str) -> dict:
        return self.store[SCHEMA_FILES.get(name, name)]

    # ---- detection -------------------------------------------------------

    def detect(self, data: Any) -> str | None:
        """Return the best-matching top-level shape name, or None.

        Uses structural signatures (fast, robust to partial data) rather than
        full validation, so a slightly-off bundle still routes to the right
        renderer and gets a useful violation report.
        """
        if not isinstance(data, dict):
            return None
        keys = set(data)
        if {"document", "pages", "extraction"} & keys and "document" in keys:
            return "docray-ingest"
        if "resource" in keys and "provenance" in keys and "document" not in keys:
            return "extract-report"
        datacite_req = {"identifier", "creators", "titles", "publisher",
                        "publication_year", "resource_type"}
        if len(datacite_req & keys) >= 4:
            return "datacite-resource"
        # Fall back to whichever schema it validates cleanest against.
        best, best_n = None, None
        for shape in TOP_SHAPES:
            n = len(self.validate(data, shape))
            if best_n is None or n < best_n:
                best, best_n = shape, n
        return best

    # ---- validation ------------------------------------------------------

    def validate(self, data: Any, shape: str, *, limit: int = 200) -> list[Violation]:
        root = self.schema(shape)
        # Prefer jsonschema when available for full draft-07 semantics. We hand
        # it a fully-inlined, ref-free schema so its resolver (whose behavior
        # varies across versions) never has to chase our cross-file $ids.
        try:
            from jsonschema import Draft7Validator
            inlined = self._inline(root, root, set())
            errs = sorted(Draft7Validator(inlined).iter_errors(data),
                          key=lambda e: list(e.absolute_path))
            return [Violation("/".join(str(p) for p in e.absolute_path), e.message)
                    for e in errs][:limit]
        except ImportError:
            pass
        acc: list[Violation] = []
        self._check(data, root, root, "", acc, limit)
        return acc[:limit]

    # ---- ref inlining (for the jsonschema path) --------------------------

    def _resolve_ref(self, ref: str, root: dict) -> tuple[Any, dict]:
        if ref.startswith("#"):
            target: Any = root
            new_root = root
        else:
            fname = ref.split("#", 1)[0]
            new_root = self.store.get(fname, {})
            target = new_root
            ref = "#" + ref.split("#", 1)[1] if "#" in ref else "#"
        for part in ref.lstrip("#/").split("/"):
            if part == "":
                continue
            target = target.get(part, {}) if isinstance(target, dict) else {}
        return target, new_root

    def _inline(self, node: Any, root: dict, seen: set) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                key = (id(root), node["$ref"])
                if key in seen:
                    return {}  # cycle guard (our schemas are acyclic anyway)
                target, troot = self._resolve_ref(node["$ref"], root)
                return self._inline(target, troot, seen | {key})
            return {k: self._inline(v, root, seen)
                    for k, v in node.items() if k not in ("$id", "$schema", "definitions")}
        if isinstance(node, list):
            return [self._inline(x, root, seen) for x in node]
        return node

    # ---- built-in draft-07 subset ---------------------------------------

    def _deref(self, node: dict, root: dict) -> tuple[dict, dict]:
        seen = 0
        while isinstance(node, dict) and "$ref" in node and seen < 20:
            seen += 1
            ref = node["$ref"]
            if ref.startswith("#"):
                target = root
                for part in ref.lstrip("#/").split("/"):
                    if part == "":
                        continue
                    target = target.get(part, {}) if isinstance(target, dict) else {}
                node = target
            else:
                fname = ref.split("#", 1)[0]
                new_root = self.store.get(fname)
                if new_root is None:
                    return node, root
                frag = ref.split("#", 1)[1] if "#" in ref else ""
                target = new_root
                for part in frag.lstrip("/").split("/"):
                    if part == "":
                        continue
                    target = target.get(part, {}) if isinstance(target, dict) else {}
                node, root = (target or new_root), new_root
        return node, root

    def _matches(self, data: Any, schema: dict, root: dict) -> bool:
        probe: list[Violation] = []
        self._check(data, schema, root, "", probe, limit=1)
        return not probe

    def _check(self, data: Any, schema: dict, root: dict,
               path: str, acc: list[Violation], limit: int) -> None:
        if len(acc) >= limit:
            return
        schema, root = self._deref(schema, root)
        if not isinstance(schema, dict):
            return

        t = schema.get("type")
        if t is not None and not _type_ok(data, t):
            acc.append(Violation(path, f"expected type {t}, got {_jtype(data)}"))
            return

        if "const" in schema and data != schema["const"]:
            acc.append(Violation(path, f"must equal {schema['const']!r}"))
        if "enum" in schema and data not in schema["enum"]:
            acc.append(Violation(path, f"{data!r} not in {schema['enum']}"))

        if isinstance(data, str):
            if "minLength" in schema and len(data) < schema["minLength"]:
                acc.append(Violation(path, f"shorter than minLength {schema['minLength']}"))
            if "maxLength" in schema and len(data) > schema["maxLength"]:
                acc.append(Violation(path, f"longer than maxLength {schema['maxLength']}"))
            pat = schema.get("pattern")
            if pat and not re.search(pat, data):
                acc.append(Violation(path, f"does not match /{pat}/"))

        if isinstance(data, (int, float)) and not isinstance(data, bool):
            for kw, ok in (("minimum", data >= schema.get("minimum", data)),
                           ("maximum", data <= schema.get("maximum", data)),
                           ("exclusiveMinimum", data > schema.get("exclusiveMinimum", data)),
                           ("exclusiveMaximum", data < schema.get("exclusiveMaximum", data))):
                if kw in schema and not ok:
                    acc.append(Violation(path, f"violates {kw} {schema[kw]}"))

        if isinstance(data, dict):
            self._check_object(data, schema, root, path, acc, limit)
        elif isinstance(data, list):
            if "minItems" in schema and len(data) < schema["minItems"]:
                acc.append(Violation(path, f"fewer than minItems {schema['minItems']}"))
            items = schema.get("items")
            if isinstance(items, dict):
                for i, el in enumerate(data):
                    self._check(el, items, root, f"{path}[{i}]", acc, limit)

        for sub in schema.get("allOf", []):
            self._check(data, sub, root, path, acc, limit)
        if "if" in schema:
            branch = "then" if self._matches(data, schema["if"], root) else "else"
            if branch in schema:
                self._check(data, schema[branch], root, path, acc, limit)

    def _check_object(self, data: dict, schema: dict, root: dict,
                      path: str, acc: list[Violation], limit: int) -> None:
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in data:
                acc.append(Violation(_join(path, req), "required property is missing"))
        if schema.get("additionalProperties") is False:
            for key in data:
                if key not in props:
                    acc.append(Violation(_join(path, key), "unexpected property (additionalProperties: false)"))
        for key, subschema in props.items():
            if key in data:
                self._check(data[key], subschema, root, _join(path, key), acc, limit)
        deps = schema.get("dependencies", {})
        for key, required in deps.items():
            if key in data and isinstance(required, list):
                for dep in required:
                    if dep not in data:
                        acc.append(Violation(_join(path, key), f"requires sibling property '{dep}'"))


def _jtype(v: Any) -> str:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    if v is None:
        return "null"
    return type(v).__name__


def _type_ok(v: Any, t: Any) -> bool:
    if isinstance(t, list):
        return any(_type_ok(v, one) for one in t)
    if t == "object":
        return isinstance(v, dict)
    if t == "array":
        return isinstance(v, list)
    if t == "string":
        return isinstance(v, str)
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    if t == "boolean":
        return isinstance(v, bool)
    if t == "null":
        return v is None
    return True


def _join(path: str, key: str) -> str:
    return f"{path}/{key}" if path else key


def locate_schema_dir(override: str | None = None) -> Path | None:
    """Find the schema directory, preferring live repo copies over vendored.

    Search order: explicit override, then the repo's canonical locations under
    ST_ROOT, then the vendored fallback next to this module.
    """
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    root = os.environ.get("ST_ROOT")
    if root:
        candidates.append(Path(root) / "docs" / "shared" / "schemas")
        candidates.append(Path(root) / "tools" / "pdf-extract" / "schemas")
    candidates.append(Path(__file__).resolve().parent / "schemas")
    for c in candidates:
        if c.is_dir() and (c / SCHEMA_FILES["docray-ingest"]).exists():
            return c
    return None


def load_contract(override: str | None = None) -> Contract:
    d = locate_schema_dir(override)
    if d is None:
        raise FileNotFoundError(
            "could not locate pdf-extract schemas (looked under $ST_ROOT and "
            "the vendored fallback); pass --schemas DIR"
        )
    store: dict[str, dict] = {}
    for fname in SCHEMA_FILES.values():
        p = d / fname
        if p.exists():
            store[fname] = json.loads(p.read_text(encoding="utf-8"))
    return Contract(store=store, source_dir=d)
