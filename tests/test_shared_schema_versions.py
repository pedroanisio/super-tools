"""Every shared JSON Schema declares a semantic version.

CLAUDE.md requires schema files to carry a major.minor.patch version. The
schemas under docs/shared/schemas/ declare it in a top-level `schemaVersion`
annotation (the name the repo already uses for semver-versioned contracts,
see tools/repo). draft-07 ignores unknown keywords, so validators are
unaffected. tools/docray-html/schemas/ vendors fallback copies of the same
files; each copy must declare the same version as its source.
"""

import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SHARED = REPO / "docs" / "shared" / "schemas"
VENDORED = REPO / "tools" / "docray-html" / "schemas"
VERSION_KEY = "schemaVersion"

# semver.org 2.0.0 reference expression: no leading zeros in numeric parts,
# optional pre-release and build metadata.
SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)


def is_semver(value: object) -> bool:
    return isinstance(value, str) and SEMVER.fullmatch(value) is not None


def schema_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.json"))


def declared_version(path: Path) -> object:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise AssertionError(f"{path}: top level is not a JSON object")
    return data.get(VERSION_KEY)


class SemverPatternTests(unittest.TestCase):
    def test_accepts_valid_versions(self):
        for value in ("0.0.0", "1.0.0", "10.20.30", "1.2.3-rc.1", "1.2.3+build.5",
                      "1.0.0-alpha+001"):
            with self.subTest(value=value):
                self.assertTrue(is_semver(value))

    def test_rejects_invalid_versions(self):
        for value in (None, 1, 1.0, "", "1", "1.0", "v1.0.0", "01.0.0", "1.02.0",
                      "1.0.0.0", "1.0.0-", "1.0.0+", " 1.0.0", "1.0.0\n",
                      "1.0.0-01"):
            with self.subTest(value=value):
                self.assertFalse(is_semver(value))


class SharedSchemaVersionTests(unittest.TestCase):
    def test_shared_directory_has_schemas(self):
        self.assertTrue(schema_files(SHARED), f"no *.json under {SHARED}")

    def test_every_shared_schema_declares_semver(self):
        for path in schema_files(SHARED):
            with self.subTest(schema=path.name):
                version = declared_version(path)
                self.assertTrue(
                    is_semver(version),
                    f"{path.relative_to(REPO)}: {VERSION_KEY}={version!r} "
                    f"is not a semantic version",
                )

    def test_vendored_copies_match_shared_versions(self):
        shared = {p.name: declared_version(p) for p in schema_files(SHARED)}
        vendored = schema_files(VENDORED)
        self.assertTrue(vendored, f"no *.json under {VENDORED}")
        for path in vendored:
            with self.subTest(schema=path.name):
                self.assertIn(path.name, shared,
                              f"{path.relative_to(REPO)} has no shared source")
                self.assertEqual(declared_version(path), shared[path.name])


if __name__ == "__main__":
    unittest.main()
