"""lexicon-bundle's README and MANPAGE describe what the code actually writes.

- The CSV column lists in the README's output table equal the headers the CSV
  writers emit.
- The canonical surface is the DOMINANT casing (most frequent across the corpus,
  ties broken by the surface string), not the first one seen; the MANPAGE says so.
"""

import csv
import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_DIR = REPO / "tools" / "lexicon-bundle"


def load_main():
    spec = importlib.util.spec_from_file_location(
        "lexicon_bundle_main", TOOL_DIR / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = load_main()


def occurrence(envelope, source_ulid, surface, count, first_index):
    return {"envelope_ulid": envelope, "source_ulid": source_ulid,
            "surface": surface, "count": count, "first_index": first_index,
            "positions": list(range(first_index, first_index + count))}


def sample_lexicon():
    """'brazil' first seen as 'brazil' (earliest envelope) but mostly 'Brazil'."""
    contributions = [
        {"key": "brazil", "occurrences": [occurrence("01A", "01A-T", "brazil", 1, 3)]},
        {"key": "brazil", "occurrences": [occurrence("01B", "01B-T", "Brazil", 5, 0)]},
    ]
    return MOD.merge(contributions, {"01A": 0, "01B": 1}, keep_positions=True)


def readme_columns(filename: str) -> list[str]:
    """The column list on the README output-table row for FILE: the row's last
    backticked span, comma-separated."""
    readme = (TOOL_DIR / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines()
               if line.startswith(f"| `{filename}` |"))
    spans = re.findall(r"`([^`]+)`", row.split("|")[2])
    return [part.strip() for part in spans[-1].split(",")]


def csv_header(writer, lexicon) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "out.csv"
        writer(path, lexicon)
        with path.open(encoding="utf-8", newline="") as fh:
            return next(csv.reader(fh))


def manpage_text() -> str:
    src = (TOOL_DIR / "main.py").read_text(encoding="utf-8")
    block = src.split("# MANPAGE >>>", 1)[1].split("# MANPAGE <<<", 1)[0]
    body = " ".join(line.lstrip("#").strip() for line in block.splitlines())
    return re.sub(r"\s+", " ", body)


class CsvColumnsDocumentedTests(unittest.TestCase):
    def test_provenance_csv_columns_match_readme(self):
        self.assertEqual(readme_columns("provenance.csv"),
                         csv_header(MOD.write_provenance_csv, sample_lexicon()))

    def test_lexicon_csv_columns_match_readme(self):
        self.assertEqual(readme_columns("lexicon.csv"),
                         csv_header(MOD.write_lexicon_csv, sample_lexicon()))


class CanonicalSurfaceTests(unittest.TestCase):
    def test_canonical_is_the_dominant_casing_not_the_first_seen(self):
        (entry,) = sample_lexicon()
        self.assertEqual(entry["canonical"], "Brazil")
        self.assertEqual(entry["surface_variants"], {"Brazil": 5, "brazil": 1})
        # the elected ulid still comes from the earliest envelope
        self.assertEqual(entry["ulid"], "01A-T")

    def test_ties_are_broken_by_the_surface_string(self):
        self.assertEqual(
            MOD.dominant_surface(MOD.Counter({"brazil": 2, "Brazil": 2}), "x"),
            "Brazil")

    def test_manpage_describes_the_dominant_casing(self):
        text = manpage_text()
        self.assertNotIn("first seen", text)
        self.assertIn("most frequent casing", text)

    def test_readme_does_not_tie_the_ulid_to_the_surface_source(self):
        # sample_lexicon elects ulid 01A-T (source 01A) and canonical "Brazil"
        # (source 01B): the two are elected independently.
        readme = re.sub(r"\s+", " ", (TOOL_DIR / "README.md").read_text(encoding="utf-8"))
        self.assertNotIn("the same source that supplies the canonical surface", readme)
        self.assertIn("elected independently", readme)


if __name__ == "__main__":
    unittest.main()
