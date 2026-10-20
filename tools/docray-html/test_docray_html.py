"""Tests for docray-html: schema detection, validation, and rendering.

Run: python3 -m unittest discover -s tools/docray-html
Uses only stdlib. Schemas are located from the repo/vendored copies.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("ST_ROOT", str(HERE.parents[1]))

import main as M  # noqa: E402
import contract as contract_mod  # noqa: E402
from normalize import build_view  # noqa: E402
import render as render_mod  # noqa: E402
import geometry_layout as geo  # noqa: E402


def _run(ordinal, page, x0, y0, x1, y1, text):
    return {"ordinal": ordinal, "page_number": page, "page_width": 612.0, "page_height": 792.0,
            "char_start": ordinal, "char_end": ordinal + 1,
            "bbox_x0": x0, "bbox_y0": y0, "bbox_x1": x1, "bbox_y1": y1, "text": text}


def _geo_runs():
    # body font height 10; running header (top margin, small), one big heading,
    # a body line (3 word-runs), and a 2-row aligned table.
    return [
        _run(1, 1, 50, 770, 120, 778, "1.3 Design | 5"),          # running header -> dropped
        _run(2, 1, 72, 700, 240, 716, "Big Heading"),             # h=16 -> heading (h2)
        _run(3, 1, 50, 645, 70, 655, "This"),
        _run(4, 1, 74, 645, 82, 655, "is"),
        _run(5, 1, 86, 645, 130, 655, "body."),
        _run(6, 1, 50, 595, 58, 605, "A"),
        _run(7, 1, 120, 595, 128, 605, "1"),
        _run(8, 1, 200, 595, 208, 605, "x"),
        _run(9, 1, 50, 580, 58, 590, "B"),
        _run(10, 1, 120, 580, 128, 590, "2"),
        _run(11, 1, 200, 580, 208, 590, "y"),
    ]


def _resource() -> dict:
    return {
        "identifier": {"value": "10.1234/abc", "identifier_type": "DOI"},
        "creators": [{"name": "Ada Lovelace"}],
        "titles": [{"value": "A General Treatise"}, {"value": "On Engines", "title_type": "Subtitle"}],
        "publisher": "Analytical Press",
        "publication_year": "1843",
        "resource_type": {"value": "Report", "general": "Text"},
        "language": "en",
    }


def _report() -> dict:
    return {
        "resource": _resource(),
        "provenance": [
            {"field": "identifier", "value": "10.1234/abc", "source": "text-scan", "confidence": 0.85}
        ],
    }


def _ingest() -> dict:
    return {
        "document": {
            "source_uri": "file:///paper.pdf", "mime_type": "application/pdf",
            "byte_size": 1024, "content_sha256": "a" * 64, "page_count": 2,
            "char_count": 40, "scan_score": 0.0, "text_sha256": "b" * 64,
            "text_quality": {"space_ratio": 0.16, "mean_token_len": 4.2, "plausible": None},
        },
        "datacite": _resource(),
        "text_source": "lopdf",
        "content": {"full_text": "Chapter 1\nThe Beginning\nHello world.\n"},
        "pages": [
            {"page_number": 1, "page_width": 612.0, "page_height": 792.0, "has_text": True,
             "text_run_count": 3, "text": "Chapter 1\nThe Beginning\nHello world.", "char_start": 0, "char_end": 20},
            {"page_number": 2, "page_width": 612.0, "page_height": 792.0, "has_text": False,
             "text_run_count": 0, "text": "", "char_start": 20, "char_end": 20},
        ],
        "images": [],
        "provenance": [],
        "extraction": {"stages": ["acquired", "extracted"], "detector": "pdf-extract", "detector_version": "0.1.0"},
    }


class ExitStatusTests(unittest.TestCase):
    def test_usage_errors_do_not_read_or_write(self):
        for argv in ([], ["bundle.json", "--unknown"], ["bundle.json", "--format", "bad"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(M, "read_input") as read, \
                    patch.object(Path, "write_text") as write:
                with self.assertRaises(SystemExit) as exc:
                    M.main(argv)
                self.assertEqual(exc.exception.code, 2)
                read.assert_not_called()
                write.assert_not_called()

    def test_unreadable_input_exits_3(self):
        for error in (FileNotFoundError("missing"), PermissionError("denied"), OSError("unreadable")):
            with self.subTest(error=error), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(Path, "read_text", side_effect=error), \
                    patch.object(Path, "write_text") as write:
                with self.assertRaises(SystemExit) as exc:
                    M.main(["bundle.json", "-o", "output.html"])
                self.assertEqual(exc.exception.code, 3)
                write.assert_not_called()

    def test_invalid_input_exits_3(self):
        for text in ("{", "[]", "{}"):
            with self.subTest(text=text), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(Path, "read_text", return_value=text), \
                    patch.object(M.contract_mod, "load_contract", return_value=contract_mod.Contract(store={}, source_dir=None)):
                with self.assertRaises(SystemExit) as exc:
                    M.main(["bundle.json"])
                self.assertEqual(exc.exception.code, 3)

    def test_missing_validation_schemas_exit_3(self):
        with contextlib.redirect_stderr(io.StringIO()), patch.object(M, "read_input", return_value=_report()), \
                patch.object(M.contract_mod, "load_contract", side_effect=FileNotFoundError("schemas")):
            with self.assertRaises(SystemExit) as exc:
                M.main(["bundle.json", "--validate"])
            self.assertEqual(exc.exception.code, 3)


class ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.c = contract_mod.load_contract()

    def test_detect_report(self) -> None:
        self.assertEqual(self.c.detect(_report()), "extract-report")

    def test_detect_ingest(self) -> None:
        self.assertEqual(self.c.detect(_ingest()), "docray-ingest")

    def test_detect_bare_resource(self) -> None:
        self.assertEqual(self.c.detect(_resource()), "datacite-resource")

    def test_valid_report(self) -> None:
        self.assertEqual(self.c.validate(_report(), "extract-report"), [])

    def test_valid_ingest(self) -> None:
        self.assertEqual(self.c.validate(_ingest(), "docray-ingest"), [])

    def test_violation_bad_year(self) -> None:
        bad = _report()
        bad["resource"]["publication_year"] = "not-a-year"
        viols = self.c.validate(bad, "extract-report")
        self.assertTrue(any("publication_year" in str(v) for v in viols), viols)

    def test_violation_missing_required(self) -> None:
        bad = _ingest()
        del bad["document"]["scan_score"]
        viols = self.c.validate(bad, "docray-ingest")
        self.assertTrue(any("scan_score" in str(v) for v in viols), viols)

    def test_violation_if_then(self) -> None:
        # has_text=false but text_run_count>0 breaks the conditional CHECK.
        bad = _ingest()
        bad["pages"][1]["has_text"] = False
        bad["pages"][1]["text_run_count"] = 5
        viols = self.c.validate(bad, "docray-ingest")
        self.assertTrue(any("text_run_count" in str(v) for v in viols), viols)

    def test_additional_property_rejected(self) -> None:
        bad = _report()
        bad["surprise"] = 1
        viols = self.c.validate(bad, "extract-report")
        self.assertTrue(any("surprise" in str(v) for v in viols), viols)


class RenderTests(unittest.TestCase):
    def _view(self, data: dict, shape: str):
        return build_view(data, shape, "test.json")

    def test_html_book_has_pages(self) -> None:
        v = self._view(_ingest(), "docray-ingest")
        html = render_mod.render_html(v, {"shape": "docray-ingest", "valid": True, "violations": []}, _ingest())
        self.assertIn("A General Treatise", html)
        self.assertIn('class="page"', html)
        self.assertIn("Chapter", html)  # section detected/rendered

    def test_html_record_card_no_pages(self) -> None:
        v = self._view(_report(), "extract-report")
        html = render_mod.render_html(v, {"shape": "extract-report", "valid": True, "violations": []}, _report())
        self.assertIn("A General Treatise", html)
        self.assertNotIn('class="page"', html)  # no page articles for metadata-only
        self.assertIn("10.1234/abc", html)

    def test_md_output(self) -> None:
        v = self._view(_ingest(), "docray-ingest")
        md = render_mod.render_md(v, {"shape": "docray-ingest", "valid": True, "violations": []})
        self.assertIn("# A General Treatise", md)
        self.assertIn("### Page 1", md)

    def test_json_summary(self) -> None:
        v = self._view(_ingest(), "docray-ingest")
        out = render_mod.render_json(v, {"shape": "docray-ingest", "valid": True, "violations": [], "schema_source": "x"})
        obj = json.loads(out)
        self.assertEqual(obj["counts"]["pages"], 2)
        self.assertEqual(obj["document"]["scan_score"], 0.0)
        self.assertEqual(obj["metadata"]["title"], "A General Treatise")


class GeometryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runs = _geo_runs()
        self.body = geo.document_body_size(self.runs)

    def test_body_size(self) -> None:
        self.assertAlmostEqual(self.body, 10.0, delta=0.1)

    def test_heading_detected(self) -> None:
        out = geo.render_page_html(self.runs, 792.0, self.body)
        self.assertIn("<h2>Big Heading</h2>", out)

    def test_running_header_dropped(self) -> None:
        out = geo.render_page_html(self.runs, 792.0, self.body)
        self.assertNotIn("| 5", out)

    def test_table_rendered_aligned(self) -> None:
        out = geo.render_page_html(self.runs, 792.0, self.body)
        self.assertIn('<pre class="tbl">', out)
        # both rows present, on separate lines, columns aligned
        self.assertRegex(out, r"A\s+1\s+x")
        self.assertRegex(out, r"B\s+2\s+y")

    def test_body_paragraph(self) -> None:
        out = geo.render_page_html(self.runs, 792.0, self.body)
        self.assertIn("<p>This is body.</p>", out)

    def test_toc_leader_not_table(self) -> None:
        # Three ToC entries (dot leader extracted as '|') that column-align —
        # must render as leader lines, NOT as a mis-detected data table.
        runs = [
            _run(1, 1, 50, 650, 65, 660, "1.1"),
            _run(2, 1, 65, 650, 141, 660, "Database"),
            _run(3, 1, 143, 650, 210, 660, "Properties|3"),
            _run(4, 1, 50, 635, 65, 645, "1.2"),
            _run(5, 1, 65, 635, 141, 645, "Database"),
            _run(6, 1, 143, 635, 219, 645, "Components|5"),
        ]
        out = geo.render_page_html(runs, 792.0, 10.0)
        self.assertNotIn('<pre class="tbl">', out)
        self.assertIn('class="lead"', out)
        self.assertIn("1.1 Database Properties", out)   # title cleaned, no pipe
        self.assertRegex(out, r'class="lp">3<')          # page number extracted

    def test_bold_italic_and_runin_split(self) -> None:
        def sr(o, x0, y0, x1, text, bold=False, italic=False, size=10.0):
            r = _run(o, 1, x0, y0, x1, y0 + 10, text)
            r.update(bold=bold, italic=italic, font_size=size)
            return r
        # Columns deliberately misaligned (only the left margin is shared) so
        # this reads as prose, not a table.
        runs = [
            sr(1, 50, 650, 92, "Alpha.", bold=True),
            sr(2, 96, 650, 130, "body"),
            sr(3, 134, 650, 168, "word", italic=True),
            sr(4, 50, 635, 88, "Beta.", bold=True),
            sr(5, 150, 635, 184, "more"),
        ]
        out = geo.render_page_html(runs, 792.0, 10.0)
        self.assertIn("<strong>Alpha.</strong>", out)
        self.assertIn("<em>word</em>", out)
        self.assertEqual(out.count("<p>"), 2)             # run-in bold split into 2 paragraphs
        self.assertIn("<strong>Beta.</strong>", out)

    def test_geometry_bundle_validates_and_renders_via_cli_path(self) -> None:
        bundle = _ingest()
        bundle["text_source"] = "pdfium"
        bundle["layout_runs"] = _geo_runs()
        c = contract_mod.load_contract()
        self.assertEqual(c.validate(bundle, "docray-ingest"), [])
        v = build_view(bundle, "docray-ingest", "g.json")
        html = render_mod.render_html(v, {"shape": "docray-ingest", "valid": True, "violations": []}, bundle)
        self.assertIn('<pre class="tbl">', html)       # geometry table, not giant headings
        self.assertIn("<h2", html)                       # heading detected
        self.assertNotIn("| 5", html)                    # running header dropped


if __name__ == "__main__":
    unittest.main()
