"""PDF version of the Markdown report (Markdown -> HTML -> WeasyPrint)."""
from __future__ import annotations

import logging
from pathlib import Path

LOG = logging.getLogger("video-analyze")

CSS = """
@page { size: A4; margin: 16mm 14mm 18mm;
        @bottom-right { content: counter(page) " / " counter(pages); font-size: 8pt; color: #777; } }
body { font-family: "DejaVu Sans", "Liberation Sans", Arial, sans-serif; font-size: 9.5pt;
       line-height: 1.45; color: #1c1c1c; }
h1 { font-size: 19pt; margin: 0 0 4pt; }
h2 { font-size: 13.5pt; margin: 18pt 0 6pt; padding-bottom: 3pt; border-bottom: 1px solid #bbb;
     break-after: avoid; }
h3 { font-size: 11pt; margin: 12pt 0 4pt; break-after: avoid; }
p, li { orphans: 3; widows: 3; }
ul { padding-left: 16pt; margin: 4pt 0; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 10pt; font-size: 8.3pt;
        table-layout: auto; }
th, td { border: 0.6px solid #c4c4c4; padding: 3pt 5pt; text-align: left; vertical-align: top;
         overflow-wrap: break-word; }
th { background: #eeeeea; white-space: nowrap; }
tr { break-inside: avoid; }
img { max-width: 100%; margin: 6pt 0 2pt; break-inside: avoid; }
code { font-family: "DejaVu Sans Mono", monospace; font-size: 8.5pt; background: #f1f1ee; padding: 0 2pt; }
"""


def write_pdf(markdown_text: str, out_dir: Path, name: str = "report.pdf") -> Path | None:
    """Render the report to PDF beside it. Returns None when the PDF libraries are missing."""
    try:
        import markdown
        from weasyprint import CSS as Stylesheet, HTML
    except (ImportError, OSError) as e:  # OSError: WeasyPrint's native libraries (pango) are absent
        LOG.warning("PDF skipped: %s (install weasyprint and markdown into the tool venv)", e)
        return None
    logging.getLogger("weasyprint").setLevel(logging.ERROR)
    logging.getLogger("fontTools").setLevel(logging.ERROR)
    body = markdown.markdown(markdown_text, extensions=["tables", "sane_lists"])
    html = f"<!doctype html><html><head><meta charset='utf-8'></head><body>{body}</body></html>"
    dest = out_dir / name
    # base_url lets the report's relative image links (annotated/…, timeline.png) resolve.
    HTML(string=html, base_url=str(out_dir.resolve()) + "/").write_pdf(dest, stylesheets=[Stylesheet(string=CSS)])
    return dest
