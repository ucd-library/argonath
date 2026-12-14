"""
Build the committed regression case, cases/synthetic-manual: a two-page
manual drawn from scratch, with the layouts the features under test need.

    uv run python -m tests.regression.build_synthetic

Page 1: a title, two columns of ragged text, and one image holding two
separate drawings (several figures sharing one image). Page 2: a heading, a
sentence, a data table, a vector chart with a caption, and a closing paragraph.

The "model replies" under pages/ are written here by hand, in the shape the
layout and figures steps produce. Needs Ghostscript to embed the fonts;
re-run it only to change the document, then check the new numbers.
"""
import json
import os
import tempfile

import pymupdf

from digtk.models import pdf_inplace
from tests.regression import harness

NAME = "synthetic-manual"
TITLE = "Field Tractor Operator Guide"
LEFT = [
    "Read this guide before the first start.",
    "Keep hands away from the drive shaft.",
    "Check the oil with the engine cold.",
    "Never refuel while the engine is hot.",
]
RIGHT = [
    "Signal clearly when sound cannot carry.",
    "Stand where the driver has a clear view.",
    "Hold each signal until it is answered.",
    "Stop work if the signaler is out of sight.",
]
SIGNALS = "Hand signals for noisy conditions: start the engine, then stop the engine."
TABLE_HEAD = ["Grade", "Service"]
TABLE_ROWS = [["SA", "Utility engines"], ["SB", "Light duty engines"], ["CD", "Severe duty diesel engines"]]
CAPTION = "Figure 1 Fuel used per hour of work"
INTRO = "Use the grade the engine maker lists for the work the tractor does."
CLOSING = "Record every oil change in the service log at the back of this guide."


def _sheet(path):
    """A 400 x 200 image with two separate drawings on a pale ground."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 400, 200))
    pix.clear_with(245)
    for x0 in (40, 240):
        for x in range(x0, x0 + 120):
            for y in range(50, 150):
                edge = x in (x0, x0 + 119) or y in (50, 149)
                pix.set_pixel(x, y, (30, 30, 30) if edge or (x - x0) == (y - 50) else (210, 210, 210))
    pix.save(path)


def _lines(page, x, y, lines, size=10):
    for i, line in enumerate(lines):
        page.insert_text((x, y + i * 16), line, fontsize=size)


def build_pdf(path, tmp):
    """Draw the two pages.

    :param str path: Output PDF (fonts not embedded yet).
    :param str tmp: Working folder.
    """
    doc = pymupdf.open()
    one = doc.new_page()  # 595 x 842
    one.insert_text((60, 80), TITLE, fontsize=20)
    _lines(one, 60, 130, LEFT)
    _lines(one, 330, 130, RIGHT)
    one.insert_text((60, 250), SIGNALS, fontsize=10)
    sheet = os.path.join(tmp, "sheet.png")
    _sheet(sheet)
    one.insert_image(pymupdf.Rect(100, 280, 500, 480), filename=sheet)

    two = doc.new_page()
    two.insert_text((60, 80), "Lubricants", fontsize=16)
    two.insert_text((60, 110), INTRO, fontsize=10)
    for r, row in enumerate([TABLE_HEAD] + TABLE_ROWS):
        y = 150 + r * 22
        two.insert_text((70, y), row[0], fontsize=10)
        two.insert_text((180, y), row[1], fontsize=10)
        two.draw_line((60, y + 6), (400, y + 6), color=(0, 0, 0))
    for i, height in enumerate((60, 110, 150)):
        two.draw_rect(pymupdf.Rect(100 + i * 70, 460 - height, 150 + i * 70, 460),
                      color=(0, 0, 0), fill=(0.5, 0.5, 0.5))
    two.insert_text((100, 490), CAPTION, fontsize=10)
    two.insert_text((60, 560), CLOSING, fontsize=10)
    doc.save(path)


def replies():
    """The hand-written layout and figures replies, per page.

    :rtype: dict
    """
    def frac(x0, y0, x1, y1):
        return [round(x0 / 595, 4), round(y0 / 842, 4), round(x1 / 595, 4), round(y1 / 842, 4)]

    def fig(n, bbox, kind, alt, extra={}):
        return {"bbox": bbox, "kind": kind, "caption": "", "label": "", "decorative": False,
                "n": n, "alt": alt, "long_description": None, "flags": [], "crop": "", **extra}

    return {
        1: {
            "layout.json": {"version": 2, "columns": 2, "blocks": [
                {"type": "heading", "level": 1, "text": TITLE},
                {"type": "text", "text": " ".join(LEFT)},
                {"type": "text", "text": " ".join(RIGHT)},
                {"type": "text", "text": SIGNALS},
            ]},
            "figures.json": [
                fig(1, frac(135, 300, 265, 460), "drawing",
                    "Hand signal for start the engine: arm circling at belt level.",
                    {"label": "start the engine"}),
                fig(2, frac(335, 300, 465, 460), "drawing",
                    "Hand signal for stop the engine: arm drawn across the neck.",
                    {"label": "stop the engine"}),
            ],
        },
        2: {
            "layout.json": {"version": 2, "columns": 1, "blocks": [
                {"type": "heading", "level": 2, "text": "Lubricants"},
                {"type": "text", "text": INTRO},
                {"type": "table", "header": TABLE_HEAD, "rows": TABLE_ROWS},
                {"type": "text", "text": CLOSING},
            ]},
            "figures.json": [
                fig(1, frac(90, 300, 300, 470), "chart",
                    "Bar chart of fuel used per hour, rising across three workloads.",
                    {"caption": CAPTION,
                     "long_description": "Three bars rise from light to heavy work; the heaviest "
                                         "uses about two and a half times the fuel of the lightest."}),
            ],
        },
    }


def main():
    case_dir = os.path.join(harness.CASES_DIR, NAME)
    with tempfile.TemporaryDirectory() as tmp:
        raw = os.path.join(tmp, "raw.pdf")
        build_pdf(raw, tmp)
        embedded = os.path.join(tmp, "embedded.pdf")
        if not pdf_inplace.embed_fonts(raw, embedded):
            raise SystemExit("Ghostscript is needed to embed the fonts")
        export = os.path.join(tmp, "export")
        for page_no, files in replies().items():
            os.makedirs(os.path.join(export, str(page_no)))
            for filename, data in files.items():
                with open(os.path.join(export, str(page_no), filename), "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=1)
        harness.record(NAME, embedded, export, {
            "root": harness.CASES_DIR, "title": TITLE,
            # the left column is read to its end before the right one starts
            "order": [[TITLE, LEFT[0], LEFT[-1], RIGHT[0], RIGHT[-1], SIGNALS],
                      ["Lubricants", INTRO, "Grade", "Service", "SA", "Utility engines", "CD", CLOSING]],
        })
    print(json.dumps(harness.load(case_dir)["expected"], indent=2))


if __name__ == "__main__":
    main()
