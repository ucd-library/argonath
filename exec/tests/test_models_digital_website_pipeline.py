import json
import os
from contextlib import contextmanager

import pytest

from digtk.lib.fs.paths import DirEntry
from digtk.lib.items import ItemLocation
from digtk.models.digital_website import pipeline

ARK = "ark:/87287/d7abc1234"

ITEM = ItemLocation(
    ark=ARK, group="g", collection="c", time="latest", item_path="item",
    bronze_binary_paths=["cask:/bronze/g/c/latest/item/photo.tiff"],
)

MULTI_ITEM = ItemLocation(
    ark=ARK, group="g", collection="c", time="latest", item_path="box-1/folder-3",
    bronze_binary_paths=[
        "cask:/bronze/g/c/latest/box-1/folder-3/photo-a.tiff",
        "cask:/bronze/g/c/latest/box-1/folder-3/photo-b.tiff",
    ],
)

# A real shape: an archival transfer supplying both a compiled PDF and per-page TIFF
# masters for the same physical document, both directly from the archiving team (see
# docs/cask-conventions.md) — neither format derived from the other.
MIXED_FORMAT_PATHS = [
    "cask:/bronze/g/c/latest/item/document.pdf",
    "cask:/bronze/g/c/latest/item/page-001.tif",
    "cask:/bronze/g/c/latest/item/page-002.tif",
]


def test_filter_binaries_by_format_returns_only_matching_extension():
    assert pipeline.filter_binaries_by_format(MIXED_FORMAT_PATHS, "pdf") == ["cask:/bronze/g/c/latest/item/document.pdf"]
    assert pipeline.filter_binaries_by_format(MIXED_FORMAT_PATHS, "image") == [
        "cask:/bronze/g/c/latest/item/page-001.tif", "cask:/bronze/g/c/latest/item/page-002.tif",
    ]


def test_filter_binaries_by_format_accepts_a_set_of_formats():
    paths = ["cask:/bronze/g/c/latest/item/movie.mp4", "cask:/bronze/g/c/latest/item/interview.wav"]
    assert pipeline.filter_binaries_by_format(paths, {"video", "audio"}) == paths


def test_filter_binaries_by_format_raises_when_nothing_matches():
    with pytest.raises(ValueError, match="no audio binaries found"):
        pipeline.filter_binaries_by_format(MIXED_FORMAT_PATHS, "audio")


def test_filter_binaries_by_format_raises_on_unrecognized_extension():
    with pytest.raises(ValueError, match="unrecognized media extension"):
        pipeline.filter_binaries_by_format(["cask:/bronze/g/c/latest/item/mystery.xyz"], "image")


def test_filter_binaries_by_format_ignores_recognized_but_unclaimed_extension():
    # Preservica's "Access" representation bundle includes a plain-text OCR
    # transcript alongside page images/a combined PDF for the same item -- a
    # recognized-but-unclaimed extension (like .txt) must not trip the
    # unrecognized-extension safety net, nor match any real format filter.
    paths = MIXED_FORMAT_PATHS + ["cask:/bronze/g/c/latest/item/document.txt"]
    assert pipeline.filter_binaries_by_format(paths, "pdf") == ["cask:/bronze/g/c/latest/item/document.pdf"]
    assert pipeline.filter_binaries_by_format(paths, "image") == [
        "cask:/bronze/g/c/latest/item/page-001.tif", "cask:/bronze/g/c/latest/item/page-002.tif",
    ]


def test_partition_by_format_splits_images_and_pdfs():
    assert pipeline.partition_by_format(MIXED_FORMAT_PATHS) == (
        ["cask:/bronze/g/c/latest/item/page-001.tif", "cask:/bronze/g/c/latest/item/page-002.tif"],
        ["cask:/bronze/g/c/latest/item/document.pdf"],
    )


def test_partition_by_format_ignores_unrecognized_and_other_formats():
    paths = [
        "cask:/bronze/g/c/latest/item/photo.tiff",
        "cask:/bronze/g/c/latest/item/reel.mp4",
        "cask:/bronze/g/c/latest/item/mystery.xyz",
    ]
    assert pipeline.partition_by_format(paths) == (["cask:/bronze/g/c/latest/item/photo.tiff"], [])


def test_partition_by_format_empty_when_no_binaries_match():
    assert pipeline.partition_by_format([]) == ([], [])


def test_detect_formats_returns_every_format_present():
    paths = MIXED_FORMAT_PATHS + ["cask:/bronze/g/c/latest/item/reel.mp4", "cask:/bronze/g/c/latest/item/interview.wav"]
    assert pipeline.detect_formats(paths) == {"pdf", "image", "video", "audio"}


def test_detect_formats_ignores_unrecognized_and_unclaimed_extensions():
    paths = [
        "cask:/bronze/g/c/latest/item/document.txt",
        "cask:/bronze/g/c/latest/item/mystery.xyz",
    ]
    assert pipeline.detect_formats(paths) == set()


def test_detect_formats_never_raises_for_a_single_format_item():
    assert pipeline.detect_formats(["cask:/bronze/g/c/latest/item/photo.tiff"]) == {"image"}


# --- build_ocr_products() ---------------------------------------------------

ORIENTATION = {
    "deskew": False,
    "angle": 0.4,
    "stats": {
        "original": {"count": 10, "avg": 90.0, "median": 90.0, "hocr_path": "/tmp/orig.hocr"},
        "deskewed": {"count": 5, "avg": 60.0, "median": 60.0, "hocr_path": "/tmp/deskew.hocr"},
    },
}


@pytest.fixture
def fake_djvu(monkeypatch):
    calls = {"parse_hocr": [], "build_djvu_xml": [], "compute_ocr_stats": []}

    def fake_parse_hocr(hocr_path):
        calls["parse_hocr"].append(hocr_path)
        return {"careas": [], "_source": hocr_path}

    def fake_build_djvu_xml(page_structure, **kwargs):
        calls["build_djvu_xml"].append({"page_structure": page_structure, **kwargs})
        return "<OBJECT/>"

    def fake_compute_ocr_stats(page_structures, *, selected, opts={}):
        calls["compute_ocr_stats"].append({"page_structures": page_structures, "selected": selected, "opts": opts})
        return {"selected": selected, "original": {}, "deskewed": {}, "config": {}}

    monkeypatch.setattr(pipeline.djvu, "parse_hocr", fake_parse_hocr)
    monkeypatch.setattr(pipeline.djvu, "build_djvu_xml", fake_build_djvu_xml)
    monkeypatch.setattr(pipeline.djvu, "compute_ocr_stats", fake_compute_ocr_stats)
    return calls


def test_build_ocr_products_writes_djvu_and_stats_files(tmp_path, fake_djvu):
    outputs = pipeline.build_ocr_products(
        ORIENTATION, str(tmp_path), "photo", False, {"width": 1024, "height": 1313},
    )

    assert [fn for fn, _ in outputs] == ["ocr.djvu", "ocr-stats.json"]
    djvu_path = dict(outputs)["ocr.djvu"]
    stats_path = dict(outputs)["ocr-stats.json"]
    assert open(djvu_path).read() == "<OBJECT/>"
    assert json.load(open(stats_path))["selected"] == "original"


def test_build_ocr_products_uses_output_name_prefix_when_multi(tmp_path, fake_djvu):
    outputs = pipeline.build_ocr_products(
        ORIENTATION, str(tmp_path), "photo-a", True, {"width": 1024, "height": 1313},
    )
    assert [fn for fn, _ in outputs] == ["photo-a-ocr.djvu", "photo-a-ocr-stats.json"]


def test_build_ocr_products_parses_hocr_for_both_orientation_candidates(tmp_path, fake_djvu):
    pipeline.build_ocr_products(ORIENTATION, str(tmp_path), "photo", False, {"width": 1024, "height": 1313})
    assert set(fake_djvu["parse_hocr"]) == {"/tmp/orig.hocr", "/tmp/deskew.hocr"}


def test_build_ocr_products_computes_scale_factor_from_ocr_prep_size_and_large_width(tmp_path, fake_djvu):
    pipeline.build_ocr_products(
        ORIENTATION, str(tmp_path), "photo", False, {"width": 1024, "height": 1313},
        opts={"ocr_prep_size": 2048},
    )
    assert fake_djvu["build_djvu_xml"][0]["scale_factor"] == pytest.approx(2.0)


def test_build_ocr_products_builds_djvu_from_the_selected_orientation(tmp_path, fake_djvu):
    deskewed_orientation = {**ORIENTATION, "deskew": True}
    pipeline.build_ocr_products(deskewed_orientation, str(tmp_path), "photo", False, {"width": 1024, "height": 1313})
    assert fake_djvu["build_djvu_xml"][0]["page_structure"]["_source"] == "/tmp/deskew.hocr"


def test_build_ocr_products_forwards_measured_angle_to_stats(tmp_path, fake_djvu):
    pipeline.build_ocr_products(ORIENTATION, str(tmp_path), "photo", False, {"width": 1024, "height": 1313})
    assert fake_djvu["compute_ocr_stats"][0]["opts"]["angle"] == 0.4


def test_cask_public_ref_converts_dispatch_prefix():
    internal = "cask:/silver/g/c/latest/item/derivatives/thumb-256.jpg"
    assert pipeline.cask_public_ref(internal) == "cask://silver/g/c/latest/item/derivatives/thumb-256.jpg"


def test_size_as_strings_stringifies_width_and_height():
    assert pipeline.size_as_strings({"width": 256, "height": 326}) == {"width": "256", "height": "326"}


def test_derivative_dir_matches_what_publish_would_use():
    assert pipeline.derivative_dir(ITEM, "public-frontend-derivatives/images/photo.tiff/images") == (
        "cask:/silver/g/c/latest/item/public-frontend-derivatives/images/photo.tiff/images"
    )


def test_derivative_dir_honors_item_path_for_multi_item():
    assert pipeline.derivative_dir(MULTI_ITEM, "ocr") == "cask:/silver/g/c/latest/box-1/folder-3/ocr"


def test_generate_thumbnail_set_names_by_semantic_size(tmp_path, monkeypatch):
    calls = []

    def fake_thumbnail(src, dest, width, opts={}):
        calls.append(width)
        with open(dest, "wb") as f:
            f.write(b"fake")

    monkeypatch.setattr(pipeline.image_magick, "thumbnail", fake_thumbnail)
    outputs = pipeline.generate_thumbnail_set("src.jpg", str(tmp_path), [256, 512, 1024], "photo", {})

    assert [filename for filename, _ in outputs] == ["small.jpg", "medium.jpg", "large.jpg"]
    assert calls == [256, 512, 1024]
    for filename, local_path in outputs:
        assert os.path.basename(local_path) != filename  # local scratch name stays stem-disambiguated
        assert os.path.exists(local_path)


def test_generate_thumbnail_set_requires_exactly_three_widths():
    with pytest.raises(ValueError, match="requires exactly 3 widths"):
        pipeline.generate_thumbnail_set("src.jpg", "/tmp", [256, 512], "photo", {})


@pytest.fixture
def fake_fs(monkeypatch):
    read_stream_calls = []

    @contextmanager
    def fake_read_stream(path, opts={}):
        read_stream_calls.append(path)
        yield iter([b"fake-source-bytes"])

    monkeypatch.setattr(pipeline.fs, "read_stream", fake_read_stream)
    return {"read_stream_calls": read_stream_calls}


def test_stage_sources_streams_every_binary_and_derives_stem(fake_fs, tmp_path):
    sources = pipeline.stage_sources(MULTI_ITEM, str(tmp_path))
    assert [s["stem"] for s in sources] == ["photo-a", "photo-b"]
    assert sorted(fake_fs["read_stream_calls"]) == sorted(MULTI_ITEM.bronze_binary_paths)
    for s in sources:
        with open(s["local_path"], "rb") as f:
            assert f.read() == b"fake-source-bytes"


def test_stage_sources_honors_explicit_bronze_binary_paths_override(fake_fs, tmp_path):
    mixed_item = ItemLocation(
        ark=ARK, group="g", collection="c", time="latest", item_path="item",
        bronze_binary_paths=MIXED_FORMAT_PATHS,
    )
    pdf_only = pipeline.filter_binaries_by_format(MIXED_FORMAT_PATHS, "pdf")

    sources = pipeline.stage_sources(mixed_item, str(tmp_path), opts={"bronze_binary_paths": pdf_only})

    assert [s["stem"] for s in sources] == ["document"]
    assert fake_fs["read_stream_calls"] == ["cask:/bronze/g/c/latest/item/document.pdf"]


@pytest.fixture
def fake_derivative(monkeypatch):
    calls = []

    def fake_write(**kwargs):
        calls.append(kwargs)
        dest = pipeline.derivative.dest_path(
            type=kwargs["type"], collection=kwargs["collection"],
            rel_path=kwargs["rel_path"], opts=kwargs.get("opts", {}),
        )
        return {"path": f"cask:{dest}", "links": []}

    monkeypatch.setattr(pipeline.derivative, "write", fake_write)
    return calls


def test_publish_omits_link_relation_when_not_given(fake_derivative, tmp_path):
    local_path = tmp_path / "thumb-256.jpg"
    local_path.write_bytes(b"data")

    pipeline.publish(
        ITEM, "derivatives",
        [("thumb-256.jpg", str(local_path), "cask:/bronze/g/c/latest/item/photo.tiff")],
        command=["digtk", "image", "thumbnail", ARK], params={},
    )
    assert "link_relation" not in fake_derivative[0]["opts"]


def test_publish_forwards_explicit_link_relation(fake_derivative, tmp_path):
    local_path = tmp_path / "page-000" / "thumb-256.jpg"
    local_path.parent.mkdir()
    local_path.write_bytes(b"data")

    pipeline.publish(
        ITEM, "derivatives/page-000",
        [("thumb-256.jpg", str(local_path), "cask:/bronze/g/c/latest/item/photo.tiff")],
        command=["digtk", "pdf", "derivatives", ARK], params={},
        opts={"link_relation": "https://lib.ucdavis.edu/argonath/ns#derivativeOf"},
    )
    assert fake_derivative[0]["opts"]["link_relation"] == "https://lib.ucdavis.edu/argonath/ns#derivativeOf"
    assert fake_derivative[0]["rel_path"] == "item/derivatives/page-000/thumb-256.jpg"


def test_publish_records_manifest_and_source_files(fake_derivative, tmp_path):
    local_path = tmp_path / "thumb-256.jpg"
    local_path.write_bytes(b"data")

    result = pipeline.publish(
        ITEM, "derivatives",
        [("thumb-256.jpg", str(local_path), "cask:/bronze/g/c/latest/item/photo.tiff")],
        command=["digtk", "image", "thumbnail", ARK], params={"widths": [256]},
    )
    assert result["outputs"] == ["thumb-256.jpg"]
    assert result["dir"] == "cask:/silver/g/c/latest/item/derivatives"
    manifest_call = next(c for c in fake_derivative if c["rel_path"].endswith("manifest.json"))
    manifest = json.loads(manifest_call["data"])
    assert manifest["command"] == ["digtk", "image", "thumbnail", ARK]
    assert manifest["params"] == {"widths": [256]}


def test_publish_lists_kept_outputs_without_rewriting_them(fake_derivative, tmp_path):
    local_path = tmp_path / "tiled.tif"
    local_path.write_bytes(b"data")
    bronze = "cask:/bronze/g/c/latest/item/photo.tiff"

    result = pipeline.publish(
        ITEM, "derivatives", [("tiled.tif", str(local_path), bronze)],
        command=["digtk", "image", "derivatives", ARK], params={},
        opts={"kept_outputs": [("small.jpg", bronze)]},
    )

    assert [c["rel_path"] for c in fake_derivative] == ["item/derivatives/tiled.tif", "item/derivatives/manifest.json"]
    assert result["outputs"] == ["tiled.tif", "small.jpg"]
    assert json.loads(fake_derivative[1]["data"])["outputs"] == ["tiled.tif", "small.jpg"]


def test_publish_mirrors_kept_outputs_only_when_missing(fake_derivative, no_gold_mirror, tmp_path):
    local_path = tmp_path / "tiled.tif"
    local_path.write_bytes(b"data")
    bronze = "cask:/bronze/g/c/latest/item/photo.tiff"

    pipeline.publish(
        ITEM, "derivatives", [("tiled.tif", str(local_path), bronze)],
        command=["digtk", "image", "derivatives", ARK], params={},
        opts={"kept_outputs": [("small.jpg", bronze)]},
    )

    assert no_gold_mirror == [(
        "cask:/silver/g/c/latest/item/derivatives/small.jpg",
        {"group": "g", "time": "latest", "only_missing": True},
    )]


# --- skipping already-published outputs -------------------------------------------

DERIVATIVES_DIR = "cask:/silver/g/c/latest/item/derivatives"


def _fake_listing(monkeypatch, files, manifest=None):
    names = list(files) + (["manifest.json"] if manifest is not None else [])
    monkeypatch.setattr(pipeline.fs, "ls", lambda path, opts={}: [
        DirEntry(name=name, path=f"{path}/{name}", kind="file") for name in names
    ])
    monkeypatch.setattr(pipeline.fs, "read", lambda path: json.dumps(manifest))


def test_existing_outputs_lists_files_and_manifest(monkeypatch):
    _fake_listing(monkeypatch, ["small.jpg"], {"params": {"widths": [256, 512, 1024]}})
    existing = pipeline.existing_outputs(ITEM, "derivatives", {"params": {"widths": [256, 512, 1024]}})
    assert existing["dir"] == DERIVATIVES_DIR
    assert existing["files"] == {"small.jpg"}
    assert existing["manifest"]["params"]["widths"] == [256, 512, 1024]


def test_existing_outputs_treats_changed_params_as_empty(monkeypatch):
    _fake_listing(monkeypatch, ["small.jpg"], {"params": {"widths": [256, 512, 1024]}})
    existing = pipeline.existing_outputs(ITEM, "derivatives", {"params": {"widths": [200, 400, 800]}})
    assert existing == {"dir": DERIVATIVES_DIR, "files": set(), "manifest": None}


def test_existing_outputs_missing_directory_is_empty(monkeypatch):
    def missing(path, opts={}):
        raise FileNotFoundError(path)
    monkeypatch.setattr(pipeline.fs, "ls", missing)
    assert pipeline.existing_outputs(ITEM, "derivatives")["files"] == set()


def test_existing_outputs_force_never_lists(monkeypatch):
    monkeypatch.setattr(pipeline.fs, "ls", lambda path, opts={}: pytest.fail("force should not list"))
    assert pipeline.existing_outputs(ITEM, "derivatives", {"force": True})["files"] == set()


def _status(files, manifest, ocr_files):
    images = {"dir": DERIVATIVES_DIR, "files": set(files), "manifest": manifest}
    return pipeline.derivative_set_status(images, set(ocr_files), {
        "prep": ["prep.jpg", "prep-deskew.jpg"], "ocr_layer": ["ocr.djvu", "ocr-stats.json"],
    })


FULL_MANIFEST = {
    "params": {"orientation": {"deskew_selected": True, "stats": {}}},
    "small": {}, "medium": {}, "large": {}, "tiled": {}, "ocr": {},
}


def test_derivative_set_status_complete():
    status = _status(["small.jpg", "medium.jpg", "large.jpg", "tiled.tif"], FULL_MANIFEST, ["prep-deskew.jpg", "ocr.djvu", "ocr-stats.json"])
    assert status["complete"] is True
    assert status["prep"] == "prep-deskew.jpg"


def test_derivative_set_status_needs_manifest_entry_for_a_file():
    manifest = {key: value for key, value in FULL_MANIFEST.items() if key != "tiled"}
    status = _status(["small.jpg", "medium.jpg", "large.jpg", "tiled.tif"], manifest, ["prep.jpg", "ocr.djvu", "ocr-stats.json"])
    assert status["tiled"] is False
    assert status["thumbnails"] is True
    assert status["complete"] is False


def test_reused_orientation_needs_ocr_layer():
    status = _status([], FULL_MANIFEST, ["prep-deskew.jpg"])
    assert pipeline.reused_orientation(status) is None


def test_reused_orientation_falls_back_to_prep_filename():
    status = _status([], None, ["prep-deskew.jpg", "ocr.djvu", "ocr-stats.json"])
    assert pipeline.reused_orientation(status) == {"deskew": True, "stats": None}


def test_stored_size_converts_to_ints():
    assert pipeline.stored_size({"size": {"width": "256", "height": "300"}}) == {"width": 256, "height": 300}


# --- per-file helpers -------------------------------------------------------------

def test_select_binaries_by_filename_or_full_path_keeps_item_order():
    paths = ["cask:/b/x/a.tif", "cask:/b/x/b.tif", "cask:/b/x/c.pdf"]

    assert pipeline.select_binaries(paths, ["c.pdf", "cask:/b/x/a.tif"]) == ["cask:/b/x/a.tif", "cask:/b/x/c.pdf"]


def test_select_binaries_rejects_unknown_and_ambiguous_names():
    paths = ["cask:/b/x/Access/p1.tif", "cask:/b/x/Preservation/p1.tif"]

    with pytest.raises(ValueError, match="no source binary matches"):
        pipeline.select_binaries(paths, ["p2.tif"])
    with pytest.raises(ValueError, match="ambiguous"):
        pipeline.select_binaries(paths, ["p1.tif"])
    assert pipeline.select_binaries(paths, ["cask:/b/x/Preservation/p1.tif"]) == ["cask:/b/x/Preservation/p1.tif"]


def test_image_objects_from_manifest_rebuilds_small_medium_large():
    manifest = {
        label: {"size": {"width": str(w), "height": str(w * 2)}, "url": f"cask://x/{label}.jpg"}
        for label, w in (("small", 256), ("medium", 512), ("large", 1024))
    }

    objects = pipeline.image_objects_from_manifest(manifest, opts={"position": 3})

    assert objects[0] == {
        "@type": "ImageObject", "contentUrl": "cask://x/small.jpg", "encodingFormat": "image/jpeg",
        "position": 3, "width": 256, "height": 512,
    }
    assert [o["contentUrl"] for o in objects] == ["cask://x/small.jpg", "cask://x/medium.jpg", "cask://x/large.jpg"]
    assert "position" not in pipeline.image_objects_from_manifest(manifest)[0]


def test_publish_can_skip_the_manifest(monkeypatch, tmp_path):
    writes = []
    monkeypatch.setattr(pipeline.derivative, "write", lambda **kw: writes.append(kw["rel_path"]) or {"path": "x"})
    local = tmp_path / "f.jpg"
    local.write_bytes(b"x")

    result = pipeline.publish(ITEM, "ocr", [("f.jpg", str(local), ITEM.bronze_binary_paths[0])],
                              command=["c"], params={}, opts={"manifest": False})

    assert writes == ["item/ocr/f.jpg"]
    assert result["manifest"] is None


def test_pdf_ocr_prefix_bare_for_a_lone_pdf_and_namespaced_otherwise():
    lone = ["cask:/b/x/doc.pdf"]
    two_pdfs = ["cask:/b/x/a.pdf", "cask:/b/x/b.pdf"]
    with_image = ["cask:/b/x/doc.pdf", "cask:/b/x/page.tif"]

    assert pipeline.pdf_ocr_prefix(lone, lone[0]) == ""
    assert pipeline.pdf_ocr_prefix(two_pdfs, two_pdfs[1]) == "b/"
    assert pipeline.pdf_ocr_prefix(with_image, with_image[0]) == "doc/"


ITEM_DIR = "cask:/bronze/preservica/c/latest/tree/item"


def test_drop_access_duplicates_prefers_the_preservation_master():
    paths = [
        f"{ITEM_DIR}/Access/item.pdf",
        f"{ITEM_DIR}/Access/page_001.jpg",
        f"{ITEM_DIR}/Access/page_002.jpg",
        f"{ITEM_DIR}/Preservation/page_001.tif",
    ]
    assert pipeline.drop_access_duplicates(paths) == [
        f"{ITEM_DIR}/Access/item.pdf",
        f"{ITEM_DIR}/Access/page_002.jpg",  # no master for page 2
        f"{ITEM_DIR}/Preservation/page_001.tif",
    ]


def test_drop_access_duplicates_only_matches_within_the_same_item():
    paths = [
        "cask:/bronze/g/c/latest/tree/a/Access/page_001.jpg",
        "cask:/bronze/g/c/latest/tree/b/Preservation/page_001.tif",
    ]
    assert pipeline.drop_access_duplicates(paths) == paths


def test_filter_binaries_by_format_uses_masters_over_access_copies():
    paths = [f"{ITEM_DIR}/Access/page_001.jpg", f"{ITEM_DIR}/Preservation/page_001.tif"]
    assert pipeline.filter_binaries_by_format(paths, "image") == [f"{ITEM_DIR}/Preservation/page_001.tif"]
