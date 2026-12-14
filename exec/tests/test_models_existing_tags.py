import shutil

import pikepdf
import pymupdf
import pytest
from pikepdf import Dictionary, Name

from digtk.models import existing_tags, pdf_inplace, pdf_tag

HEADING_LAYOUT = {"blocks": [
    {"type": "heading", "level": 1, "text": "Annual Report"},
    {"type": "text", "text": "Revenue grew in every quarter."},
]}
# fractions of the 595 x 842 page; chart from (90, 190) to (300, 430) points
CHART = {"bbox": [90 / 595, 190 / 842, 300 / 595, 430 / 842], "alt": "Bars rising from 2021.",
         "caption": "", "kind": "chart"}

needs_tools = pytest.mark.skipif(
    shutil.which("gs") is None or shutil.which("verapdf") is None, reason="Ghostscript and veraPDF needed")


def _text_pdf(path, pages=1):
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page()
        page.insert_text((72, 80), "Annual Report", fontsize=20)
        page.insert_text((72, 120), "Revenue grew in every quarter.", fontsize=11)
    doc.save(str(path))
    return str(path)


def _chart_pdf(path):
    """A heading and a vector chart (two bars)."""
    doc = pymupdf.open()
    page = doc.new_page()  # 595 x 842
    page.insert_text((72, 80), "Annual Report", fontsize=20)
    page.draw_rect(pymupdf.Rect(100, 200, 160, 400), color=(0, 0, 0), fill=(0.5, 0.5, 0.5))
    page.draw_rect(pymupdf.Rect(200, 260, 260, 400), color=(0, 0, 0), fill=(0.5, 0.5, 0.5))
    doc.save(str(path))
    return str(path)


def _icon_pdf(tmp_path, pages=2):
    """Pages that each draw the same small image under a line of text."""
    img = tmp_path / "icon.png"
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40))
    pix.clear_with(200)
    pix.save(str(img))
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page()
        page.insert_text((72, 80), "Caution: hot surface.", fontsize=11)
        page.insert_image(pymupdf.Rect(100, 300, 140, 340), filename=str(img))
    path = tmp_path / "icons.pdf"
    doc.save(str(path))
    return str(path)


ICON = {"bbox": [95 / 595, 295 / 842, 145 / 595, 345 / 842], "alt": "Warning triangle.", "kind": "drawing"}


def _tagged(tmp_path, src, opts, name="tagged.pdf"):
    dest = tmp_path / name
    pdf_inplace.tag_pdf_inplace(src, str(dest), "Report", opts)
    return str(dest)


def _edit(path, change):
    """Apply change(pdf) to a PDF in place."""
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        change(pdf)
        pdf.save(path)
    return path


def _strip_alts(pdf):
    for elem, role, _ in existing_tags.walk_tree(pdf):
        if role == "Figure" and "/Alt" in elem:
            del elem["/Alt"]


def _codes(report):
    return [p["code"] for p in report["problems"]]


# --- inspect -----------------------------------------------------------------

def test_inspect_untagged_pdf(tmp_path):
    report = existing_tags.inspect(_text_pdf(tmp_path / "plain.pdf"))

    assert report["tagged"] is False and report["usable"] is False
    assert _codes(report) == ["NOT_TAGGED"]
    assert existing_tags.summary(report) == "no existing tags"


def test_inspect_finds_sound_tags_usable(tmp_path):
    tagged = _tagged(tmp_path, _chart_pdf(tmp_path / "chart.pdf"),
                     {"layouts": [HEADING_LAYOUT], "figures": [[CHART]]})

    report = existing_tags.inspect(tagged)

    assert report["tagged"] is True and report["usable"] is True
    assert report["problems"] == [] and report["unmarked"] == 0
    assert report["counts"]["Figure"] == 1 and report["counts"]["H1"] == 1
    assert report["figures"] == 1 and report["figures_without_alt"] == 0
    assert existing_tags.summary(report).startswith("existing tags are sound: 1 figure(s) (0 without alt text)")


def test_inspect_counts_figures_without_alt_as_fixable(tmp_path):
    tagged = _edit(_tagged(tmp_path, _chart_pdf(tmp_path / "chart.pdf"), {"figures": [[CHART]]}), _strip_alts)

    report = existing_tags.inspect(tagged)

    assert report["figures_without_alt"] == 1
    assert "FIGURE_ALT" in report["fixable"]
    assert report["usable"] is True  # missing alt text is added, not a reason to rebuild


def test_inspect_flags_content_that_is_neither_tagged_nor_artifact(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def add_unmarked(pdf):
        page = pdf.pages[0]
        page.contents_add(b"q 0 0 10 10 re f Q", prepend=False)

    report = existing_tags.inspect(_edit(tagged, add_unmarked))

    assert report["usable"] is False
    assert _codes(report) == ["UNMARKED_CONTENT"]
    assert report["unmarked"] == 1
    assert "1 drawing operation(s) on 1 page(s)" in report["problems"][0]["detail"]


def test_inspect_flags_heading_levels(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def demote(pdf):
        for elem, role, _ in existing_tags.walk_tree(pdf):
            if role == "H1":
                elem.S = Name.H3

    report = existing_tags.inspect(_edit(tagged, demote))

    assert _codes(report) == ["HEADING_ORDER"]
    assert report["problems"][0]["detail"] == "the first heading is H3, not H1"


def test_inspect_flags_skipped_heading_levels(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def add_h3(pdf):
        doc = pdf.Root.StructTreeRoot.K
        doc.K.append(pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.H3, P=doc)))

    report = existing_tags.inspect(_edit(tagged, add_h3))

    assert [p["detail"] for p in report["problems"]] == ["1 heading(s) skip a level"]


def test_inspect_flags_list_and_table_nesting(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def bad_nesting(pdf):
        doc = pdf.Root.StructTreeRoot.K

        def elem(role, parent, kids=()):
            e = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name("/" + role), P=parent,
                                             K=pikepdf.Array(kids)))
            return e

        para = elem("P", doc)
        item = elem("LI", doc, [para])            # LI holding a P directly
        doc.K.append(elem("L", doc, [item]))
        cell = elem("TD", doc)
        doc.K.append(elem("Table", doc, [cell]))  # a cell with no row

    report = existing_tags.inspect(_edit(tagged, bad_nesting))

    assert sorted(_codes(report)) == ["LIST_STRUCTURE", "TABLE_STRUCTURE"]
    assert report["usable"] is False


def test_inspect_allows_grouping_elements_inside_lists(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def grouped_list(pdf):
        doc = pdf.Root.StructTreeRoot.K
        body = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.LBody, P=doc))
        item = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.LI, P=doc, K=pikepdf.Array([body])))
        group = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.NonStruct, P=doc,
                                             K=pikepdf.Array([item])))
        doc.K.append(pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.L, P=doc,
                                                  K=pikepdf.Array([group]))))

    assert existing_tags.inspect(_edit(tagged, grouped_list))["usable"] is True


def test_inspect_follows_the_role_map(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def custom_role(pdf):
        for elem, role, _ in existing_tags.walk_tree(pdf):
            if role == "P":
                elem.S = Name("/BodyText")

    unmapped = existing_tags.inspect(_edit(tagged, custom_role))
    assert _codes(unmapped) == ["UNKNOWN_ROLES"]
    assert "BodyText" in unmapped["problems"][0]["detail"]

    def add_map(pdf):
        pdf.Root.StructTreeRoot.RoleMap = Dictionary(BodyText=Name.P)

    mapped = existing_tags.inspect(_edit(tagged, add_map))
    assert mapped["usable"] is True and mapped["counts"]["P"] >= 1


def test_inspect_wants_headings_in_a_long_document(tmp_path):
    pages = existing_tags.HEADINGS_MIN_PAGES
    long_doc = _tagged(tmp_path, _text_pdf(tmp_path / "long.pdf", pages), {}, "long-tagged.pdf")
    short_doc = _tagged(tmp_path, _text_pdf(tmp_path / "short.pdf", pages - 1), {}, "short-tagged.pdf")

    assert _codes(existing_tags.inspect(long_doc)) == ["NO_HEADINGS"]
    assert existing_tags.inspect(short_doc)["usable"] is True


def test_inspect_reports_missing_document_entries(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def strip(pdf):
        del pdf.Root["/Lang"]
        del pdf.docinfo["/Title"]
        del pdf.Root["/MarkInfo"]

    report = existing_tags.inspect(_edit(tagged, strip))

    assert report["fixable"] == ["LANGUAGE", "TITLE", "MARKED"]
    assert report["usable"] is True


# --- page_marks --------------------------------------------------------------

def test_page_marks_boxes_a_figures_content(tmp_path):
    tagged = _tagged(tmp_path, _chart_pdf(tmp_path / "chart.pdf"), {"figures": [[CHART]]})

    with pikepdf.open(tagged) as pdf:
        marks = existing_tags.page_marks(pdf.pages[0])
        fig = next(e for e, role, _ in existing_tags.walk_tree(pdf) if role == "Figure")
        mcids = [m for _, m in existing_tags._figure_content(fig, {pdf.pages[0].obj.objgen: 0})]

    assert marks["unmarked"] == 0 and marks["painted"] > 0
    boxes = [marks["boxes"][m] for m in mcids]
    # the two bars, in PDF space (y up from the bottom of the 842 pt page)
    assert min(b[0] for b in boxes) == pytest.approx(100, abs=1)
    assert max(b[2] for b in boxes) == pytest.approx(260, abs=1)
    assert min(b[1] for b in boxes) == pytest.approx(842 - 400, abs=1)
    assert max(b[3] for b in boxes) == pytest.approx(842 - 200, abs=1)


def test_page_marks_counts_unmarked_content_inside_a_form(tmp_path):
    src = _text_pdf(tmp_path / "plain.pdf")

    def add_form(pdf):
        form = pdf.make_stream(b"0 0 20 20 re f")
        form.Type, form.Subtype, form.BBox = Name.XObject, Name.Form, [0, 0, 20, 20]
        page = pdf.pages[0]
        page.Resources.XObject = Dictionary(Fm0=form)
        page.contents_add(b"/Artifact BMC 0 0 5 5 re f EMC /Fm0 Do", prepend=False)

    with pikepdf.open(_edit(src, add_form)) as pdf:
        marks = existing_tags.page_marks(pdf.pages[0])

    # the two text lines and the form's fill; the artifact rectangle is marked
    assert marks["unmarked"] == 3
    assert marks["painted"] == 4


def test_page_marks_on_an_unparseable_page_reports_nothing(tmp_path):
    src = _text_pdf(tmp_path / "plain.pdf")

    def corrupt(pdf):
        pdf.pages[0].Contents = pdf.make_stream(b"BT (unterminated")

    with pikepdf.open(_edit(src, corrupt)) as pdf:
        marks = existing_tags.page_marks(pdf.pages[0])

    assert marks["boxes"] == {} and marks["unmarked"] in (0, 1)


# --- geometry ----------------------------------------------------------------

def test_fraction_box_flips_y_and_undoes_rotate_specs():
    page_box = [0, 0, 600, 800]
    # 60 pt from the left, 80 pt from the top, 120 x 160 pt
    assert existing_tags._fraction_box([60, 560, 180, 720], page_box, 0) == pytest.approx([0.1, 0.1, 0.3, 0.3])
    for rotate in (90, 180, 270):
        rendered = existing_tags._fraction_box([60, 560, 180, 720], page_box, rotate)
        back = pdf_inplace._rotate_specs([{"bbox": rendered}], rotate)[0]["bbox"]
        assert back == pytest.approx([0.1, 0.1, 0.3, 0.3])


def test_overlap_is_a_share_of_the_smaller_box():
    assert existing_tags._overlap([0, 0, 1, 1], [0.2, 0.2, 0.4, 0.4]) == pytest.approx(1.0)
    assert existing_tags._overlap([0, 0, 0.2, 0.2], [0.1, 0, 0.3, 0.2]) == pytest.approx(0.5)
    assert existing_tags._overlap([0, 0, 0.1, 0.1], [0.5, 0.5, 0.6, 0.6]) == 0.0


# --- complete ----------------------------------------------------------------

def test_complete_gives_a_figure_the_alt_of_the_spec_that_covers_it(tmp_path):
    tagged = _edit(_tagged(tmp_path, _chart_pdf(tmp_path / "chart.pdf"),
                           {"layouts": [HEADING_LAYOUT], "figures": [[CHART]]}), _strip_alts)
    with pikepdf.open(tagged) as pdf:
        before = [role for _, role, _ in existing_tags.walk_tree(pdf)]
    dest = tmp_path / "kept.pdf"
    elsewhere = {"bbox": [0.7, 0.8, 0.9, 0.95], "alt": "Not this one."}

    stats = existing_tags.complete(tagged, str(dest), "Fallback title", {
        "figures": [[elsewhere, dict(CHART, alt="Sales bars rising.")]],
        "describe": lambda page, bbox: pytest.fail("a spec covers this figure"),
    })

    assert stats["existing_tags"] == "kept"
    assert (stats["alt_added"], stats["alt_from_figures"], stats["figures_without_alt"]) == (1, 1, 0)
    assert (stats["figures"], stats["headings"]) == (1, 1)
    with pikepdf.open(str(dest)) as pdf:
        after = existing_tags.walk_tree(pdf)
        assert [role for _, role, _ in after] == before  # the structure itself is untouched
        fig = next(e for e, role, _ in after if role == "Figure")
        assert str(fig.Alt) == "Sales bars rising."
        assert str(pdf.pages[0].Tabs) == "/S"
        assert str(pdf.docinfo["/Title"]) == "Report"  # the PDF's own title wins
        assert bool(pdf.Root.ViewerPreferences.DisplayDocTitle)
    assert existing_tags.inspect(str(dest))["figures_without_alt"] == 0


def test_complete_keeps_alt_text_that_is_already_there(tmp_path):
    tagged = _tagged(tmp_path, _chart_pdf(tmp_path / "chart.pdf"), {"figures": [[CHART]]})
    dest = tmp_path / "kept.pdf"

    stats = existing_tags.complete(tagged, str(dest), "Report", {
        "figures": [[dict(CHART, alt="A different description.")]]})

    assert stats["alt_added"] == 0
    with pikepdf.open(str(dest)) as pdf:
        fig = next(e for e, role, _ in existing_tags.walk_tree(pdf) if role == "Figure")
        assert str(fig.Alt) == "Bars rising from 2021."


def test_complete_describes_uncovered_figures_once_per_image(tmp_path):
    tagged = _edit(_tagged(tmp_path, _icon_pdf(tmp_path), {"figures": [[ICON], [ICON]]}), _strip_alts)
    dest = tmp_path / "kept.pdf"
    asked = []

    def describe(page_index, bbox):
        asked.append((page_index, bbox))
        return "Caution symbol."

    stats = existing_tags.complete(tagged, str(dest), "Report", {"describe": describe})

    assert stats["alt_added"] == 2 and stats["alt_from_figures"] == 0
    assert len(asked) == 1  # the same icon on the second page reuses the answer
    page_index, bbox = asked[0]
    assert page_index == 0
    # the icon sits at (100, 300)-(140, 340) points from the top left of a 595 x 842 page
    assert bbox == pytest.approx([100 / 595, 300 / 842, 140 / 595, 340 / 842], abs=0.01)
    with pikepdf.open(str(dest)) as pdf:
        alts = [str(e.Alt) for e, role, _ in existing_tags.walk_tree(pdf) if role == "Figure"]
    assert alts == ["Caution symbol.", "Caution symbol."]


def test_complete_leaves_a_figure_it_cannot_describe(tmp_path):
    tagged = _edit(_tagged(tmp_path, _icon_pdf(tmp_path, pages=1), {"figures": [[ICON]]}), _strip_alts)
    dest = tmp_path / "kept.pdf"

    silent = existing_tags.complete(tagged, str(dest), "Report", {"describe": lambda page, bbox: ""})
    no_callback = existing_tags.complete(tagged, str(dest), "Report", {})

    assert silent["figures_without_alt"] == 1 and silent["alt_added"] == 0
    assert no_callback["figures_without_alt"] == 1


def test_complete_counts_a_figure_with_no_drawn_content(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT]})

    def add_empty_figure(pdf):
        doc = pdf.Root.StructTreeRoot.K
        doc.K.append(pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.Figure, P=doc)))

    dest = tmp_path / "kept.pdf"
    stats = existing_tags.complete(_edit(tagged, add_empty_figure), str(dest), "Report", {
        "describe": lambda page, bbox: pytest.fail("nothing to crop")})

    assert stats["figures"] == 1 and stats["figures_without_alt"] == 1


def test_complete_fills_in_missing_language_and_title(tmp_path):
    tagged = _tagged(tmp_path, _text_pdf(tmp_path / "plain.pdf"), {"layouts": [HEADING_LAYOUT], "lang": "fr-FR"})

    def strip(pdf):
        del pdf.docinfo["/Title"]
        del pdf.Root["/MarkInfo"]
        del pdf.Root["/ViewerPreferences"]

    dest = tmp_path / "kept.pdf"
    existing_tags.complete(_edit(tagged, strip), str(dest), "Given title", {"lang": "en-US"})

    with pikepdf.open(str(dest)) as pdf:
        assert str(pdf.Root.Lang) == "fr-FR"  # the PDF's own language is kept
        assert str(pdf.docinfo["/Title"]) == "Given title"
        assert bool(pdf.Root.MarkInfo.Marked)
        assert bool(pdf.Root.ViewerPreferences.DisplayDocTitle)
        with pdf.open_metadata() as meta:
            assert meta["pdfuaid:part"] == "1"
            assert meta["dc:title"] == "Given title"


@needs_tools
def test_kept_tags_with_alt_added_pass_pdf_ua(tmp_path):
    embedded = tmp_path / "embedded.pdf"
    assert pdf_inplace.embed_fonts(_chart_pdf(tmp_path / "chart.pdf"), str(embedded))
    tagged = _edit(_tagged(tmp_path, str(embedded), {"layouts": [HEADING_LAYOUT], "figures": [[CHART]]}),
                   _strip_alts)
    assert pdf_tag.validate_ua(tagged)["compliant"] is False  # the figure has no alt text
    dest = tmp_path / "kept.pdf"

    existing_tags.complete(tagged, str(dest), "Report", {"figures": [[CHART]]})

    assert pdf_tag.validate_ua(str(dest))["compliant"] is True
