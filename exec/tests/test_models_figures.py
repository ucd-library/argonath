import json

import pymupdf
import pytest

from digtk.lib import ai, derivative, fs
from digtk.lib.items import ItemLocation
from digtk.models import figures

ITEM = ItemLocation(
    ark="ark:/87287/d7abc1234", group="g", collection="c", time="latest", item_path="item",
    bronze_binary_paths=["cask:/bronze/g/c/latest/item/report.pdf"],
)
PAGE = {"source_path": "cask:/bronze/g/c/latest/item/report.pdf", "filename": "report.pdf",
        "stem": "report", "kind": "pdf", "page_no": 2, "count": 3, "page_tag": "page-001"}
BASE = "cask:/silver/g/c/latest/item/accessibility/report.pdf"


@pytest.fixture
def page_image(tmp_path):
    path = tmp_path / "page.png"
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 1000, 800))
    pix.clear_with(200)
    pix.save(str(path))
    return str(path)


@pytest.fixture
def written(monkeypatch):
    out = []

    def fake_write(*, type, collection, rel_path, data, source_files, opts={}):
        out.append({"rel_path": rel_path, "data": data, "source_files": source_files, "opts": opts})
        return {"path": f"cask:/silver/g/c/latest/{rel_path}"}
    monkeypatch.setattr(derivative, "write", fake_write)
    return out


def _serve(monkeypatch, table):
    def fake_read(path):
        if path in table:
            return table[path]
        raise FileNotFoundError(path)
    monkeypatch.setattr(fs, "read", fake_read)


def _chat(answers):
    seen = []
    answers = iter(answers)

    def fake(message, opts={}):
        seen.append((message, opts))
        return next(answers)
    return fake, seen


# --- parsing ------------------------------------------------------------------

def test_clamp_box_converts_pads_and_drops_slivers():
    assert figures._clamp_box([100, 200, 500, 600]) == [0.092, 0.192, 0.508, 0.608]
    assert figures._clamp_box([500, 600, 100, 200]) == [0.092, 0.192, 0.508, 0.608]
    assert figures._clamp_box([0, 0, 1000, 5]) is None  # a rule
    assert figures._clamp_box(["x", 0, 1, 1]) is None


@pytest.mark.parametrize("raw, count", [
    ('{"figures": [{"bbox": [1, 2, 3, 4]}]}', 1),
    ('[{"bbox_2d": [1, 2, 3, 4]}, {"bbox": [5, 6, 7, 8]}]', 2),
    ('```json\n{"bbox": [1, 2, 3, 4], "kind": "photo"}\n```', 1),
    ('{"figures": []}', 0),
])
def test_parse_figure_list_shapes(raw, count):
    assert len(figures._parse_figure_list(raw)) == count


def test_parse_figure_list_none_on_garbage():
    assert figures._parse_figure_list("I see a chart.") is None


def test_detect_normalizes_kinds_and_decorative(monkeypatch):
    fake, seen = _chat(['{"figures": [{"bbox": [100, 100, 600, 500], "kind": "Chart", "caption": " Fig 1 "},'
                        '{"bbox": [0, 0, 100, 100], "kind": "ornament"},'
                        '{"bbox": [0, 0, 100, 100], "kind": "weird"}]}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    found = figures.detect("p.jpg")
    assert [f["kind"] for f in found] == ["chart", "ornament", "drawing"]
    assert found[0]["caption"] == "Fig 1" and found[0]["decorative"] is False
    assert found[1]["decorative"] is True
    assert seen[0][1]["temperature"] == 0.0


def test_detect_asks_for_small_inline_pictures_and_keeps_their_label(monkeypatch):
    fake, seen = _chat(['{"figures": [{"bbox": [360, 200, 480, 310], "kind": "drawing", "caption": "",'
                        ' "label": " Start the Engine: "}]}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    found = figures.detect("p.jpg")
    assert "Small pictures count" in seen[0][0]
    assert seen[0][1]["max_tokens"] == figures._DETECT_MAX_TOKENS
    assert found[0]["label"] == "Start the Engine:" and found[0]["caption"] == ""


def test_detect_shared_or_mislabeled_caption_goes_to_the_first_figure(monkeypatch):
    fake, _seen = _chat(['{"figures": ['
                         '{"bbox": [100, 100, 400, 300], "kind": "drawing", "caption": "", "label": "Figure 3-2 OIL LABELS"},'
                         '{"bbox": [100, 320, 400, 520], "kind": "drawing", "caption": "Figure 3-2 OIL LABELS"}]}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    first, second = figures.detect("p.jpg")
    assert (first["caption"], first["label"]) == ("Figure 3-2 OIL LABELS", "")
    assert (second["caption"], second["label"]) == ("", "Figure 3-2 OIL LABELS")


# --- sharper crops and page context ------------------------------------------

@pytest.fixture
def manual_pdf(tmp_path):
    """A text PDF page (595 x 842) with two labeled paragraphs and a figure reference."""
    path = tmp_path / "manual.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 100, 250, 160),
                        "Start the Engine: Move arm in a circle at belt level.", fontsize=10)
    page.insert_textbox(pymupdf.Rect(320, 100, 520, 160),
                        "Stop the engine: Move your right arm across your neck.", fontsize=10)
    page.insert_textbox(pymupdf.Rect(50, 300, 520, 360),
                        "Fuel leaves the tank through a filter (see Fig. 4-1). Keep the filter clean.", fontsize=10)
    page.insert_textbox(pymupdf.Rect(50, 600, 520, 630), "Figure 4-1 BASIC FUEL SYSTEM.", fontsize=10)
    doc.save(str(path))
    return str(path)


def _pdf_page(pdf_path, tmp_path, width=595):
    """A staged PDF page entry plus the small page image detection would run on."""
    image = tmp_path / "vision.png"
    with pymupdf.open(pdf_path) as doc:
        zoom = width / doc[0].rect.width
        doc[0].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).save(str(image))
    return {**PAGE, "page_no": 1, "count": 1, "pdf_path": pdf_path}, str(image)


def test_source_crop_renders_a_pdf_figure_sharper_than_the_page_image(manual_pdf, tmp_path):
    page, image = _pdf_page(manual_pdf, tmp_path)
    box = [0.1, 0.1, 0.3, 0.2]
    plain = pymupdf.Pixmap(figures.crop(image, box).data)
    sharp = pymupdf.Pixmap(figures.source_crop(page, image, box).data)
    assert plain.width == pytest.approx(119, abs=2)  # all the page image has
    assert sharp.width == pytest.approx(992, abs=4)  # 119pt at the 600 dpi cap


def test_source_crop_falls_back_when_the_page_image_is_another_shape(manual_pdf, tmp_path, page_image):
    page, _image = _pdf_page(manual_pdf, tmp_path)
    cropped = pymupdf.Pixmap(figures.source_crop(page, page_image, [0.1, 0.25, 0.6, 0.75]).data)
    assert (cropped.width, cropped.height) == (500, 400)  # from the 1000 x 800 page image


def test_source_crop_without_a_source_uses_the_page_image(page_image):
    cropped = pymupdf.Pixmap(figures.source_crop(PAGE, page_image, [0.1, 0.25, 0.6, 0.75]).data)
    assert (cropped.width, cropped.height) == (500, 400)


def test_source_crop_with_no_page_image_renders_from_the_pdf(manual_pdf, tmp_path):
    page, _image = _pdf_page(manual_pdf, tmp_path)
    sharp = pymupdf.Pixmap(figures.source_crop(page, None, [0.1, 0.1, 0.3, 0.2]).data)
    assert sharp.width == pytest.approx(992, abs=4)


def test_source_crop_with_no_page_image_and_no_pdf_raises():
    with pytest.raises(ValueError, match="no source to crop"):
        figures.source_crop(PAGE, None, [0.1, 0.1, 0.3, 0.2])


def test_nearby_text_is_the_labeled_paragraph_nearest_the_figure(manual_pdf, tmp_path):
    page, _image = _pdf_page(manual_pdf, tmp_path)
    blocks = figures.page_text_blocks(page)
    fig = {"bbox": [0.45, 0.1, 0.52, 0.2], "caption": "", "label": "Start the Engine:"}
    assert figures.nearby_text(blocks, fig) == "Start the Engine: Move arm in a circle at belt level."


def test_nearby_text_collects_sentences_citing_the_figure_number(manual_pdf, tmp_path):
    page, _image = _pdf_page(manual_pdf, tmp_path)
    blocks = figures.page_text_blocks(page)
    fig = {"bbox": [0.1, 0.45, 0.9, 0.7], "caption": "Figure 4-1 BASIC FUEL SYSTEM.", "label": ""}
    assert figures.nearby_text(blocks, fig) == "Fuel leaves the tank through a filter (see Fig. 4-1)."


def test_nearby_text_leads_with_the_group_caption_above_an_uncaptioned_figure(tmp_path):
    path = tmp_path / "signals.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 60, 520, 90), "Figure 1-4 THESE UNIVERSAL HAND SIGNALS.", fontsize=10)
    page.insert_textbox(pymupdf.Rect(50, 200, 250, 260), "Stop: Raise your arm fully up.", fontsize=10)
    doc.save(str(path))
    blocks = figures.page_text_blocks({**PAGE, "page_no": 1, "pdf_path": str(path)})
    fig = {"bbox": [0.45, 0.22, 0.6, 0.32], "caption": "", "label": "Stop"}
    assert figures.nearby_text(blocks, fig) == (
        "[Caption for the group this figure belongs to: Figure 1-4 THESE UNIVERSAL HAND SIGNALS.] "
        "Stop: Raise your arm fully up.")
    captioned = {"bbox": [0.45, 0.22, 0.6, 0.32], "caption": "Figure 9-9 OTHER.", "label": ""}
    assert "group" not in figures.nearby_text(blocks, captioned)


def test_nearby_text_is_empty_without_a_text_layer_or_a_match(manual_pdf, tmp_path):
    page, _image = _pdf_page(manual_pdf, tmp_path)
    assert figures.page_text_blocks(PAGE) == []
    assert figures.nearby_text(figures.page_text_blocks(page),
                               {"bbox": [0, 0, 1, 1], "caption": "", "label": "Lower equipment"}) == ""


def test_page_figures_describes_from_the_pdf_with_page_context(monkeypatch, manual_pdf, tmp_path, written):
    _serve(monkeypatch, {})
    page, image = _pdf_page(manual_pdf, tmp_path)
    fake, seen = _chat([
        '{"figures": [{"bbox": [450, 100, 520, 200], "kind": "drawing", "label": "Start the Engine"}]}',
        '{"alt": "Start-the-engine signal: arm circling at belt level."}',
    ])
    monkeypatch.setattr(ai, "chat_completion", fake)

    figures.page_figures(ITEM, page, image, {})

    assert 'What the page says about it' in seen[1][0]
    assert "Move arm in a circle at belt level." in seen[1][0]
    assert pymupdf.Pixmap(seen[1][1]["image"].data).height > 500  # not the ~84px page-image crop


# --- describe -----------------------------------------------------------------

def test_describe_chart_asks_for_long_description(monkeypatch):
    fake, seen = _chat(['{"alt": "Sales rose.", "long_description": "Bars for 2021-2023."}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    alt, long_desc, flags = figures.describe("img", "chart", "Fig 1", {"title": "Report"})
    assert (alt, long_desc, flags) == ("Sales rose.", "Bars for 2021-2023.", [])
    assert '"long_description": 2-5 sentences' in seen[0][0]


def test_describe_flags_missing_long_description(monkeypatch):
    fake, _ = _chat(['{"alt": "A map.", "long_description": null}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    assert figures.describe("img", "map", "", {})[2] == ["NO_LONG_DESCRIPTION"]


def test_describe_photo_gets_no_long_description_ask(monkeypatch):
    fake, seen = _chat(['{"alt": "A barn."}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    figures.describe("img", "photo", "", {})
    assert '"long_description" to null' in seen[0][0]


def test_describe_plain_kind_may_still_carry_labeled_parts(monkeypatch):
    fake, seen = _chat(['{"alt": "Tractor hydraulic system.", "long_description": "Pump, valve and cylinder."}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    alt, long_desc, flags = figures.describe("img", "drawing", "", {})
    assert "unless the figure carries labeled parts" in seen[0][0]
    assert long_desc == "Pump, valve and cylinder." and flags == []


def test_describe_passes_the_label_as_context(monkeypatch):
    fake, seen = _chat(['{"alt": "Arm circling at belt level."}'] * 2)
    monkeypatch.setattr(ai, "chat_completion", fake)
    figures.describe("img", "drawing", "", {"label": "Start the Engine:"})
    figures.describe("img", "drawing", "", {})
    assert "Nearby text it illustrates: Start the Engine:." in seen[0][0]
    assert "not carrying it out" in seen[0][0]
    assert "Nearby text" not in seen[1][0]


def test_describe_comic_panel_is_a_scene_with_long_description(monkeypatch):
    fake, seen = _chat(['{"alt": "Two men argue in a street.", "long_description": null}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    flags = figures.describe("img", "drawing", "", {"comic": True})[2]
    prompt = seen[0][0]
    assert '"long_description": 2-5 sentences' in prompt
    assert figures.COMIC_INSTRUCTIONS in prompt
    assert "Do not transcribe visible text." in prompt
    assert flags == ["NO_LONG_DESCRIPTION"]


def test_describe_shortens_long_alt(monkeypatch):
    fake, _ = _chat(['{"alt": "' + "x" * 200 + '"}', '{"alt": "Short."}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    assert figures.describe("img", "photo", "", {})[:1] == ("Short.",)


def test_describe_unparseable_is_a_flag(monkeypatch):
    fake, _ = _chat(["no"])
    monkeypatch.setattr(ai, "chat_completion", fake)
    assert figures.describe("img", "photo", "", {}) == ("", None, ["ERROR:unparseable-model-output"])


def test_crop_returns_jpeg_of_the_region(page_image):
    cropped = figures.crop(page_image, [0.1, 0.25, 0.6, 0.75])
    assert cropped.mimetype == "image/jpeg"
    pix = pymupdf.Pixmap(cropped.data)
    assert (pix.width, pix.height) == (500, 400)


def test_crop_limits_size(page_image):
    pix = pymupdf.Pixmap(figures.crop(page_image, [0, 0, 1, 1], {"max_px": 250}).data)
    assert max(pix.width, pix.height) == 250


# --- for_tagger / review CSV --------------------------------------------------

def test_for_tagger_skips_decorative_rejected_and_unspoken():
    figs = [
        {"bbox": [0, 0, 1, 1], "alt": "A chart.", "long_description": "Rises.", "kind": "chart"},
        {"bbox": [0, 0, 1, 1], "alt": "Logo.", "decorative": True},
        {"bbox": [0, 0, 1, 1], "alt": "Bad.", "flag": "NO_LONG_DESCRIPTION;reject"},
        {"bbox": [0, 0, 1, 1], "alt": ""},
    ]
    assert figures.for_tagger(figs) == [
        {"bbox": [0, 0, 1, 1], "alt": "A chart. Rises.", "caption": "", "kind": "chart",
         "keep_text": False}]


def test_for_tagger_keep_text_drops_the_caption():
    figs = [{"bbox": [0, 0, 1, 1], "alt": "Two men talk.", "caption": "Gaza, 1992", "kind": "drawing"}]
    assert figures.for_tagger(figs, keep_text=True) == [
        {"bbox": [0, 0, 1, 1], "alt": "Two men talk.", "caption": "", "kind": "drawing",
         "keep_text": True}]


def test_review_csv_round_trip_with_edits():
    rows = [{"page": 2, "n": 1, "kind": "chart", "bbox": [0.1, 0.2, 0.3, 0.4], "caption": "Fig 1",
             "alt": "Sales.", "long_description": None, "flags": ["NO_LONG_DESCRIPTION"]}]
    text = figures.review_rows_text(rows)
    edited = "﻿" + text.replace("Sales.", "Sales by year.").replace(",,NO_LONG", ",y,NO_LONG")
    parsed = figures.parse_review(edited)
    assert list(parsed) == [2]
    rec = parsed[2][0]
    assert rec["bbox"] == [0.1, 0.2, 0.3, 0.4]
    assert rec["alt"] == "Sales by year."
    assert rec["flag"] == "NO_LONG_DESCRIPTION"


def test_parse_review_reads_decorative_and_skips_bad_rows():
    text = ("page,n,kind,decorative,bbox,caption,alt,long_description,flag,notes,crop\n"
            "1,1,logo,yes,0 0 0.5 0.5,,Logo,,,,\n"
            "x,1,logo,,0 0 1 1,,,,,,\n"
            "1,2,photo,,0 0 1,,,,,,\n")
    parsed = figures.parse_review(text)
    assert len(parsed[1]) == 1 and parsed[1][0]["decorative"] is True


def test_append_review_adds_header_once(monkeypatch, written):
    _serve(monkeypatch, {})
    figures.append_review(ITEM, "report.pdf", PAGE["source_path"], [
        {"page": 1, "n": 1, "bbox": [0, 0, 1, 1], "alt": "A."}])
    first = written[-1]["data"].decode()
    assert first.startswith("page,n,kind")
    _serve(monkeypatch, {f"{BASE}/figure-review.csv": written[-1]["data"]})
    figures.append_review(ITEM, "report.pdf", PAGE["source_path"], [
        {"page": 2, "n": 1, "bbox": [0, 0, 1, 1], "alt": "B."}])
    second = written[-1]["data"].decode()
    assert second.count("page,n,kind") == 1
    assert written[-1]["rel_path"] == "item/accessibility/report.pdf/figure-review.csv"
    assert figures.append_review(ITEM, "report.pdf", PAGE["source_path"], []) is None


# --- page_figures -------------------------------------------------------------

def test_page_figures_prefers_review_rows(monkeypatch, page_image):
    monkeypatch.setattr(ai, "chat_completion", lambda *a, **k: pytest.fail("no model calls"))
    rows = [{"bbox": [0, 0, 1, 1], "alt": "Reviewed."}]
    assert figures.page_figures(ITEM, PAGE, page_image, {"review": {2: rows}}) == (rows, False)


def test_page_figures_uses_cache(monkeypatch, page_image):
    monkeypatch.setattr(ai, "chat_completion", lambda *a, **k: pytest.fail("no model calls"))
    cached = [{"n": 1, "bbox": [0, 0, 1, 1], "alt": "Cached."}]
    _serve(monkeypatch, {f"{BASE}/2/figures.json": json.dumps(cached).encode()})
    assert figures.page_figures(ITEM, PAGE, page_image) == (cached, False)


def test_page_figures_detects_describes_and_publishes(monkeypatch, page_image, written):
    _serve(monkeypatch, {})
    fake, seen = _chat([
        '{"figures": [{"bbox": [100, 100, 600, 500], "kind": "chart", "caption": "Fig 1"},'
        '{"bbox": [700, 700, 900, 900], "kind": "ornament"}]}',
        '{"alt": "Sales rose.", "long_description": "Three bars."}',
    ])
    monkeypatch.setattr(ai, "chat_completion", fake)

    figs, fresh = figures.page_figures(ITEM, PAGE, page_image, {"title": "Report"})

    assert fresh is True
    assert len(seen) == 2  # detect + one describe (ornament skipped)
    assert "page 2 of 3" in seen[1][0]
    assert figs[0]["alt"] == "Sales rose." and figs[1]["alt"] == ""
    assert figs[0]["crop"] == "report.pdf/2/figure-1.jpg"
    paths = [w["rel_path"] for w in written]
    assert paths == ["item/accessibility/report.pdf/2/figure-1.jpg",
                     "item/accessibility/report.pdf/2/figure-2.jpg",
                     "item/accessibility/report.pdf/2/figures.json"]
    assert json.loads(written[-1]["data"])[0]["long_description"] == "Three bars."


def test_page_figures_reuses_page_alt_for_main_figure(monkeypatch, page_image, written):
    _serve(monkeypatch, {})
    fake, seen = _chat([
        '{"figures": [{"bbox": [0, 0, 900, 900], "kind": "photo"}, {"bbox": [0, 0, 200, 200], "kind": "photo"}]}',
        '{"alt": "Small photo."}',
    ])
    monkeypatch.setattr(ai, "chat_completion", fake)
    figs, _ = figures.page_figures(ITEM, PAGE, page_image, {"page_alt": "Curated alt."})
    assert [f["alt"] for f in figs] == ["Curated alt.", "Small photo."]
    assert len(seen) == 2


def test_page_figures_does_not_cache_unusable_detection(monkeypatch, page_image, written):
    _serve(monkeypatch, {})
    fake, _ = _chat(["sorry"])
    monkeypatch.setattr(ai, "chat_completion", fake)
    assert figures.page_figures(ITEM, PAGE, page_image) == ([], False)
    assert written == []


def test_page_figures_comic_describes_a_page_without_panels_whole(monkeypatch, page_image, written):
    _serve(monkeypatch, {})
    fake, seen = _chat(["sorry", '{"alt": "A crowded market.", "long_description": "Stalls line a street."}'])
    monkeypatch.setattr(ai, "chat_completion", fake)
    figs, fresh = figures.page_figures(ITEM, PAGE, page_image, {"comic": True})
    assert fresh is True and len(seen) == 2
    assert figs[0]["bbox"] == figures.WHOLE_PAGE and figs[0]["kind"] == "drawing"
    assert figs[0]["long_description"] == "Stalls line a street."
    assert written[-1]["rel_path"].endswith("figures.json")


def test_page_figures_comic_ignores_the_caption(monkeypatch, page_image, written):
    _serve(monkeypatch, {})
    fake, seen = _chat([
        '{"figures": [{"bbox": [0, 0, 500, 500], "kind": "drawing", "caption": "WE WAITED"}]}',
        '{"alt": "A man waits.", "long_description": "He sits alone."}',
    ])
    monkeypatch.setattr(ai, "chat_completion", fake)
    figures.page_figures(ITEM, PAGE, page_image, {"comic": True})
    assert "WE WAITED" not in seen[1][0]


def test_image_pages_use_the_file_dir():
    image_page = dict(PAGE, kind="image", filename="photo.tif", page_no=None)
    assert figures.page_dir(image_page) == ("accessibility", "photo.tif")
    assert figures.page_dir(PAGE) == ("accessibility", "report.pdf", "2")


def test_describe_prompt_carries_the_guide_for_the_figure_kind():
    chart = figures._describe_prompt("chart", "", {})
    assert "UC Davis Library alt text writing guide" in chart
    assert "key finding or trend" in chart and "Photograph:" not in chart
    photo = figures._describe_prompt("photo", "", {})
    assert "Photograph:" in photo and "Object or artifact:" in photo
    assert "key finding or trend" not in photo
    # an ornament gets the principles only
    assert figures._describe_prompt("ornament", "", {}).count("\n- ") == len(figures.alt_utils.GUIDE_PRINCIPLES)
