"""
Accessibility derivative generation — the Dagster/CLI-facing orchestrators
around the pike-tools accessibility modules (alt_utils, pdf_utils, pdf_tag)
and the ported vision-layout generator (layout), none of which were wired
into any command before this.

generate_alt_text(): AI-generated ADA/WCAG alt text. Resolves the target (an
ARK or a staged workspace item — see digtk.lib.items.resolve_target()), reads
the item's descriptive metadata (title/description/date/creator) for prompt
context when it has a bronze sidecar, and generates alt text for each image
binary and each page of each PDF binary, against a plain resized JPEG built
from the source binary (digtk.models.prep.vision_image()) — not the raw
binary (could be a huge TIFF) or an OCR-prep image (contrast-tuned for
Tesseract, not human/vision-model viewing). Each result is written as its own
derivative, with CaskFS lineage back to the source binary and, if present,
the bronze sidecar the metadata came from.

tag_pdf(): searchable + PDF/UA-1 tagged PDF assembly. For each PDF binary,
rasterizes every page, builds a Tesseract-tuned OCR-prep image per page
(digtk.models.prep.ocr_image()), runs Tesseract for hOCR word geometry,
assembles a searchable PDF, optionally overlays alt text (generate_alt_text's
output, if present) and a vision-generated table/heading layout (layout.py,
cached as its own derivative), tags it PDF/UA-1, validates it with veraPDF,
and publishes the tagged PDF with lineage back to the source PDF and any
alt-text/layout derivatives read. A PDF that arrives already tagged is
inspected first (existing_tags.inspect()): sound tags are kept and only what
they lack is added; faulty ones are replaced, and the result records why.

prepare_tag_pdf_pages(): tag_pdf()'s per-page work (text layer, vision
layout, figures) for some or all of a PDF's pages, cached per page so separate
processes can each take a page range and a final tag_pdf() only assembles —
see digtk.models.remediation. tag_pdf() goes through the same cached per-page
functions, so both paths share one implementation.

Neither entry point reads anything `digtk showcase image|pdf derivatives`
publishes — both prepare their own inputs in-process (see digtk.models.prep).
"""
import hashlib
import json
import os
import shutil
import tempfile

from digtk.lib import derivative, fs, image_magick, items, ocr_utils, utils
from digtk.lib.config import CONFIG
from digtk.lib.schema import ARGONATH_NS
from digtk.models import (
    alt_utils, existing_tags, figures, layout, ocr, pdf_inplace, pdf_tag, pdf_utils, prep,
)

# Distinguishes this lineage from _LINK_RELATION_BY_SUBDIR's "derivativeOf"/
# "ocrPrepOf" (digtk.models.digital_website.image/.pdf) — these are accessibility
# metadata derived from a source binary, not themselves a viewable/OCR derivative.
ALT_TEXT_LINK_RELATION = f"{ARGONATH_NS}altTextOf"
LAYOUT_LINK_RELATION = f"{ARGONATH_NS}layoutOf"
TAGGED_PDF_LINK_RELATION = f"{ARGONATH_NS}taggedPdfOf"
SEARCHABLE_PDF_LINK_RELATION = f"{ARGONATH_NS}searchablePdfOf"
DOCUMENT_TEXT_LINK_RELATION = f"{ARGONATH_NS}documentTextOf"
TEXT_LAYER_LINK_RELATION = f"{ARGONATH_NS}textLayerOf"

# Per-page text-layer cache (see _cached_page_words()), next to layout.json.
TEXT_LAYER_FILE = "text-layer.json"
# Bump when _page_words()' output changes for the same inputs, to drop old caches.
TEXT_LAYER_VERSION = 1

# Not for Tesseract ('lang' is BCP-47 here).
_NON_TESSERACT_OPTS = {"lang", "min_conf", "files", "pages", "reuse_ocr", "correct", "skip_existing",
                       "name", "title", "base_sources", "alt_paths", "mode", "embed_fonts",
                       "figures", "geometry", "text_flags", "keep_tags"}
# Tesseract-opts keys that only affect tagging, never a page's words — left out
# of the text-layer cache key so changing them doesn't redo OCR.
_TAG_ONLY_OPTS = {"strict", "lookahead", "tables", "paragraphs", "validate", "vision_width",
                  "collection_context", "max_alt_chars", "transcribe_text", "comic"}

# _file_sha1() memo: (path, size, mtime_ns) -> sha1.
_SHA1_MEMO = {}
TAG_MODES = ("auto", "inplace", "rebuild")
GEOMETRIES = ("tesseract", "qwen")


def _check_geometry(opts):
    """Raise on an unknown text-layer geometry.

    :raises ValueError: If opts['geometry'] isn't one of GEOMETRIES.
    """
    geometry = opts.get("geometry", "tesseract")
    if geometry not in GEOMETRIES:
        raise ValueError(f"unknown geometry {geometry!r} (use one of {', '.join(GEOMETRIES)})")


def _check_mode(opts):
    """Raise on an unknown tag-pdf mode.

    :raises ValueError: If opts['mode'] isn't one of TAG_MODES.
    """
    mode = opts.get("mode", "auto")
    if mode not in TAG_MODES:
        raise ValueError(f"unknown tag-pdf mode {mode!r} (use one of {', '.join(TAG_MODES)})")


def _document_mode(pages, opts):
    """Decide whether one PDF is tagged in place or rebuilt.

    :param list[dict] pages: stage_pages() entries of one PDF (any subset of its pages).
    :param dict opts: 'mode' ('auto' default — in place when any page of the
        whole PDF has extractable text, else rebuild; 'inplace'; 'rebuild').
    :returns: (inplace, text_flags) — text_flags has one bool per page of the
        whole PDF ([] in rebuild mode).
    :rtype: tuple[bool, list[bool]]
    """
    mode = opts.get("mode", "auto")
    text_flags = pdf_inplace.text_pages(pages[0]["pdf_path"]) if mode != "rebuild" else []
    return mode == "inplace" or (mode == "auto" and any(text_flags)), text_flags


def _page_opts(opts, flat):
    """_page_words() opts for a document's step opts.

    :param dict opts: tag_pdf()/build_pdf() step opts.
    :param bool flat: True when tagging in place (OCR laid over the original page).
    :returns: {'tesseract_opts', 'reuse_ocr', 'correct', 'geometry', 'flat'}
    :rtype: dict
    """
    # Tesseract gets its own 'lang' from CONFIG
    return {
        "tesseract_opts": {k: v for k, v in opts.items() if k not in _NON_TESSERACT_OPTS},
        "reuse_ocr": opts.get("reuse_ocr", True), "correct": bool(opts.get("correct")),
        "geometry": opts.get("geometry", "tesseract"), "flat": flat,
    }


def _generate_and_write(item, vision_image, source_files, rel_path, metadata, opts):
    """Generate alt text for one image and publish it as a derivative.

    :param digtk.lib.items.ItemLocation item: Resolved item location.
    :param str vision_image: Local path to the resized JPEG (prep.vision_image())
        — passed straight through to alt_utils.generate_alt() as the vision input.
    :param list[str] source_files: Lineage sources — the source binary, plus the
        bronze sidecar `metadata` came from when there is one.
    :param str rel_path: rel_path (items.dest_rel()) to publish to.
    :param dict metadata: alt_utils.build_alt_prompt() metadata (title/description/
        date/creator, plus 'page' for a PDF page).
    :param dict opts: alt_utils.generate_alt() opts.
    :returns: {"alt": str, "description": str|None, "long_description": str|None,
        "flags": [str], "path": "cask:/..."}
    :rtype: dict
    """
    alt, description, long_description, flags = alt_utils.generate_alt(vision_image, metadata, opts)
    doc = {"alt": alt, "description": description, "long_description": long_description, "flags": flags}
    payload = json.dumps(doc, indent=2).encode()
    write_result = derivative.write(
        type=item.dest_type, collection=item.collection, rel_path=rel_path, data=payload,
        source_files=source_files,
        opts={**items.dest_opts(item), "replace": True, "link_relation": ALT_TEXT_LINK_RELATION},
    )
    return {**doc, "path": write_result["path"]}


def _sidecar_sources(item):
    """The bronze sidecar as a lineage source, when the item has one.

    :param digtk.lib.items.ItemLocation item: Resolved item location.
    :returns: [sidecar_path], or [] for a workspace item.
    :rtype: list[str]
    """
    return [item.sidecar_path] if item.sidecar_path else []


def generate_alt_text(target, opts={}):
    """Generate and publish AI alt text for every image binary, and every page of
    every PDF binary, in an item.

    :param str|digtk.lib.items.ItemLocation target: Item ARK, 'cask:/workspace/...'
        item path, or a resolved location — see digtk.lib.items.resolve_target().
    :param dict opts: alt_utils.build_alt_prompt() opts (collection_context, name_people,
        transcribe_text, tone, language, max_alt_chars, extra_instructions,
        want_description, want_long), 'skip_existing' (bool — skip pages
        whose alt-text.json exists), plus 'model' forwarded to the Samwise chat call —
        see alt_utils.generate_alt() — 'vision_width' (see prep.vision_image()),
        'files' (set[str], optional — only these source filenames; naming still
        follows the whole item, see digtk.models.ocr.run_ocr()), and 'pages'
        (set[int], optional — only these PDF page numbers, see prep.stage_pages()).
    :returns: {"status": "success"|"partial", "ark": str|None, "item": str
        (see items.item_id()),
        "images": {filename: {"alt": str, "description": str|None, "flags":
            [str], "path": "cask:/..."}},
        "pdfs": {filename: {"pages": {page_no_str: {same shape as an image entry}}}},
        "failed": [{"file": str, "page": int|None, "stage": "alt-text", "error": str}]}
        — "images"/"pdfs" are only present when the item has that kind of
        binary. One page failing (e.g. Samwise still unreachable after
        digtk.lib.ai's own retries) doesn't fail the item: that page is left
        out, listed in "failed" (and logged via utils.warn()), and status is
        "partial". Re-running the command redoes every page.
    :rtype: dict
    :raises LookupError: If the target doesn't resolve to an item.
    :raises ValueError: If the item has no image or PDF binaries.
    :raises RuntimeError: If every page failed.
    """
    item = items.resolve_target(target)
    image_paths, pdf_paths = prep.partition_by_format(item.bronze_binary_paths)
    if not image_paths and not pdf_paths:
        raise ValueError(
            f"no image or PDF binaries found among this item's sources: {item.bronze_binary_paths}"
        )
    multi_image = len(image_paths) > 1
    metadata = items.metadata_for(item)

    result = {"status": "success", "ark": item.ark, "item": items.item_id(item)}
    images, pdfs, failed = {}, {}, []

    with tempfile.TemporaryDirectory() as tmp_dir:
        pages = prep.stage_pages(item, tmp_dir, opts={"files": opts.get("files"), "pages": opts.get("pages")})
        for page in pages:
            label = (f"{page['filename']} page {page['page_no']}/{page['count']}"
                     if page["kind"] == "pdf" else page["filename"])
            utils.log(f"{label}: alt text...")
            source_files = [page["source_path"]] + _sidecar_sources(item)
            if page["kind"] == "image":
                out_dir = ("accessibility",)
                out_filename = prep.output_name(page["stem"], "alt-text.json", multi_image)
                page_metadata = metadata
            else:
                out_dir = ("accessibility", page["filename"], str(page["page_no"]))
                out_filename = "alt-text.json"
                page_metadata = {**metadata, "page": (page["page_no"], page["count"])}
            rel_path = items.dest_rel(item, *out_dir, out_filename)

            existing = items.dest_dir(item, "/".join(out_dir)) + "/" + out_filename
            if opts.get("skip_existing") and fs.exists(existing):
                utils.log(f"{label}: alt text exists, skipping")
                page_result = {"skipped": "outputs exist", "path": existing}
                if page["kind"] == "image":
                    images[page["filename"]] = page_result
                else:
                    pdfs.setdefault(page["filename"], {"pages": {}})["pages"][str(page["page_no"])] = page_result
                continue

            try:
                vision_image = prep.vision_image(page, tmp_dir, opts)
                page_result = _generate_and_write(item, vision_image, source_files, rel_path, page_metadata, opts)
            except Exception as e:  # noqa: BLE001 — skip just this page, keep the rest of the item
                utils.warn(f"{label}: alt text failed, skipping page: {e}")
                failed.append({"file": page["filename"], "page": page["page_no"], "stage": "alt-text", "error": str(e)})
                continue

            if page["kind"] == "image":
                images[page["filename"]] = page_result
            else:
                pdfs.setdefault(page["filename"], {"pages": {}})["pages"][str(page["page_no"])] = page_result

    if pages and not images and not pdfs:
        raise RuntimeError(f"alt text failed for all {len(pages)} page(s): {failed[0]['error']}")

    if image_paths:
        result["images"] = images
    if pdf_paths:
        result["pdfs"] = pdfs
    if failed:
        result["status"] = "partial"
    result["failed"] = failed
    return result


def _read_json_derivative(path):
    """Best-effort read of an optional JSON derivative.

    :param str path: 'cask:/...' path.
    :returns: Parsed JSON, or None if the file doesn't exist.
    :rtype: dict|None
    """
    try:
        return json.loads(fs.read(path))
    except FileNotFoundError:
        return None


def _page_words(item, page, tmp_dir, opts):
    """Word geometry, display image and text for one PDF page.

    Reuses the `ocr` step's hOCR when it was made with the same geometry
    settings; otherwise runs orientation and Tesseract here.

    :param ItemLocation item: Resolved item location.
    :param dict page: A prep.stage_pages() entry.
    :param str tmp_dir: Local working directory.
    :param dict opts: 'tesseract_opts' (dict), 'reuse_ocr' (bool),
        'correct' (bool), 'flat' (bool — never deskew and skip the display
        image, for OCR laid over an original page), 'geometry' ('tesseract'
        default, or 'qwen' — see _vision_page_words()).
    :returns: {'display' (None when flat), 'deskew' (bool — of the display
        render), 'words', 'text', 'sources', 'reused' (bool), 'changes'
        (int|None — None when not corrected)}
    :rtype: dict
    """
    tesseract_opts = opts["tesseract_opts"]
    flat = opts.get("flat", False)
    if opts.get("geometry") == "qwen":
        return _vision_page_words(item, page, tmp_dir, opts)
    page_ocr = ocr.read_page_ocr(item, page) if opts.get("reuse_ocr", True) else None
    record = page_ocr["record"] if page_ocr else {}
    reused = ("deskew" in record and record.get("prep") == prep.geometry_opts(tesseract_opts)
              and not (flat and record["deskew"]))
    sources = []
    if reused:
        deskew, words = record["deskew"], page_ocr["words"]
        sources.append(page_ocr["hocr_path"])
    else:
        hocr_base = os.path.join(tmp_dir, f"{page['stem']}-{page['page_tag']}")
        if flat:
            deskew, ocr_path = False, f"{hocr_base}-flat.jpg"
            image_magick.prep_ocr(page["local_path"], ocr_path, {**tesseract_opts, "deskew": False})
        else:
            prepped = prep.ocr_image(page, tmp_dir, tesseract_opts)
            deskew, ocr_path = prepped["deskew"], prepped["local_path"]
        tess_result = ocr_utils.run_tesseract(ocr_path, hocr_base, tesseract_opts)
        words = pdf_utils.hocr_words(tess_result["hocr_path"])

    changes = None
    if opts.get("correct") and reused and page_ocr["transcript"]:
        corrected = ocr.corrected_words(item, page, page_ocr)
        words, changes = corrected["words"], len(corrected["changes"])
        sources.append(corrected["path"])

    transcript = page_ocr["transcript"] if reused else None
    return {
        "display": None if flat else prep.display_image(page, tmp_dir, {**tesseract_opts, "deskew": deskew}),
        "deskew": deskew,
        "words": words,
        "text": transcript.strip() if transcript else " ".join(w["text"] for w in words),
        "sources": sources,
        "reused": reused,
        "changes": changes,
    }


def _vision_page_words(item, page, tmp_dir, opts):
    """Text layer for one page from Qwen's line boxes instead of Tesseract (handwriting).

    The page is never deskewed, so the same render serves as the display image
    and as the image the boxes refer to.

    :param ItemLocation item: Resolved item location.
    :param dict page: A prep.stage_pages() entry.
    :param str tmp_dir: Local working directory.
    :param dict opts: _page_words() opts.
    :returns: _page_words()'s shape; 'changes' is 0 with 'correct' (the text
        is already the model's reading).
    :rtype: dict
    """
    tesseract_opts = opts["tesseract_opts"]
    display = prep.display_image(page, tmp_dir, {**tesseract_opts, "deskew": False})
    vision = ocr.vision_lines(item, page, display, tmp_dir, tesseract_opts)
    return {
        "display": None if opts.get("flat") else display,
        "deskew": False,
        "words": vision["lines"],
        "text": "\n".join(line["text"] for line in vision["lines"]),
        "sources": [vision["path"]] if vision["path"] else [],
        "reused": False,
        "changes": 0 if opts.get("correct") else None,
    }


def _file_sha1(path):
    """SHA-1 of a local file, memoized while the file is unchanged.

    :param str path: Local file.
    :rtype: str
    """
    stat = os.stat(path)
    memo_key = (path, stat.st_size, stat.st_mtime_ns)
    if memo_key not in _SHA1_MEMO:
        digest = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        _SHA1_MEMO[memo_key] = digest.hexdigest()
    return _SHA1_MEMO[memo_key]


def _optional_sha1(path):
    """
    :param str path: 'cask:/...' path.
    :returns: SHA-1 of the file's bytes, or None if it doesn't exist.
    :rtype: str|None
    """
    try:
        return hashlib.sha1(fs.read(path)).hexdigest()
    except FileNotFoundError:
        return None


def _text_layer_key(item, page, opts):
    """Fingerprint of everything that decides a page's _page_words() result.

    Covers the source binary's bytes, the OCR/geometry settings, and the
    upstream files _page_words() would read (the `ocr` step's hOCR, record and
    transcript, or the cached Qwen lines), so re-running OCR invalidates it.

    :param ItemLocation item: Resolved item location.
    :param dict page: A prep.stage_pages() entry.
    :param dict opts: _page_opts() result.
    :returns: Hex digest.
    :rtype: str
    """
    upstream = []
    if opts.get("geometry") == "qwen":
        upstream.append("qwen-lines.json")
    elif opts.get("reuse_ocr", True):
        upstream += ["ocr.hocr", "ocr-result.json"] + (["transcript.txt"] if opts.get("correct") else [])
    doc = {
        "version": TEXT_LAYER_VERSION,
        "source": _file_sha1(page.get("pdf_path") or page["local_path"]),
        "page_no": page["page_no"],
        "tesseract_opts": {k: v for k, v in opts["tesseract_opts"].items() if k not in _TAG_ONLY_OPTS},
        "flat": bool(opts.get("flat")), "geometry": opts.get("geometry", "tesseract"),
        "correct": bool(opts.get("correct")), "reuse_ocr": opts.get("reuse_ocr", True),
        "upstream": {name: _optional_sha1(ocr.page_output_path(item, page, name)) for name in upstream},
    }
    return hashlib.sha1(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()


def _cached_page_words(item, page, tmp_dir, opts):
    """_page_words(), cached as accessibility/<name>/<page_no>/text-layer.json.

    A cache made from the same inputs (see _text_layer_key()) is used as is —
    only the display render (not flat) is redone, from the cached deskew, with
    no OCR. Otherwise the page is rasterized, _page_words() runs, and the
    result is cached. Words are cached before any min_conf filtering.

    :param ItemLocation item: Resolved item location.
    :param dict page: A prep.stage_pages() entry.
    :param str tmp_dir: Local working directory.
    :param dict opts: _page_opts() result plus 'name' (output dir under
        accessibility/), 'page_no' (int — the page's number in that document)
        and 'raster_opts' (prep.rasterize() opts).
    :returns: _page_words()'s shape, plus 'cached' (bool).
    :rtype: dict
    """
    rel_parts = ("accessibility", opts["name"], str(opts["page_no"]), TEXT_LAYER_FILE)
    path = items.dest_dir(item, "/".join(rel_parts[:-1])) + "/" + TEXT_LAYER_FILE
    cached = _read_json_derivative(path)
    if cached and cached.get("key") == _text_layer_key(item, page, opts):
        display = None
        if not opts.get("flat"):
            prep.rasterize(page, tmp_dir, opts["raster_opts"])
            display = prep.display_image(page, tmp_dir, {**opts["tesseract_opts"], "deskew": cached["deskew"]})
        return {**{k: cached[k] for k in ("deskew", "words", "text", "sources", "reused", "changes")},
                "display": display, "cached": True}

    prep.rasterize(page, tmp_dir, opts["raster_opts"])
    result = _page_words(item, page, tmp_dir, opts)
    # Keyed after the work: the Qwen path writes its own upstream cache as it goes.
    doc = {"key": _text_layer_key(item, page, opts),
           **{k: result[k] for k in ("deskew", "words", "text", "sources", "reused", "changes")}}
    derivative.write(
        type=item.dest_type, collection=item.collection,
        rel_path=items.dest_rel(item, *rel_parts), data=json.dumps(doc, ensure_ascii=False).encode("utf-8"),
        source_files=[page["source_path"]] + result["sources"],
        opts={**items.dest_opts(item), "replace": True, "link_relation": TEXT_LAYER_LINK_RELATION},
    )
    return {**result, "cached": False}


def _publish_file(item, local_path, rel_parts, source_files, link_relation):
    """Publish a local file as an item derivative.

    :param ItemLocation item: Resolved item location.
    :param str local_path: File to publish.
    :param tuple rel_parts: Path segments under the item.
    :param list[str] source_files: Lineage sources.
    :param str link_relation: Lineage link relation.
    :returns: Published 'cask:/...' path.
    :rtype: str
    """
    with open(local_path, "rb") as f:
        data = f.read()
    return derivative.write(
        type=item.dest_type, collection=item.collection,
        rel_path=items.dest_rel(item, *rel_parts), data=data, source_files=source_files,
        opts={**items.dest_opts(item), "replace": True, "link_relation": link_relation},
    )["path"]


def _document_outputs(item, name):
    """CaskFS paths of a document's published outputs.

    :param ItemLocation item: Resolved item location.
    :param str name: Output directory name under accessibility/.
    :rtype: dict
    """
    base = items.dest_dir(item, f"accessibility/{name}")
    return {key: f"{base}/{key}.{ext}" for key, ext in
            (("tagged", "pdf"), ("searchable", "pdf"), ("text", "txt"))}


def _skip_if_built(item, name, opts):
    """With 'skip_existing', a skip result when a document's outputs all exist.

    :param ItemLocation item: Resolved item location.
    :param str name: Output directory name under accessibility/.
    :param dict opts: Step opts.
    :returns: {"skipped": reason, ...output paths}, or None to build it.
    :rtype: dict|None
    """
    if not opts.get("skip_existing"):
        return None
    outputs = _document_outputs(item, name)
    if not all(fs.exists(p) for p in outputs.values()):
        return None
    utils.log(f"{name}: outputs exist, skipping")
    return {"skipped": "outputs exist", "path": outputs["tagged"],
            "searchable_path": outputs["searchable"], "text_path": outputs["text"]}


def _build_document(item, pages, tmp_dir, opts):
    """Build, tag and publish one searchable, tagged document from staged pages.

    Shared by tag_pdf() (one document per PDF) and build_pdf() (an item's
    images as one document). Publishes tagged.pdf, searchable.pdf and text.txt.

    :param ItemLocation item: Resolved item location.
    :param list[dict] pages: prep.stage_pages() entries, in page order.
    :param str tmp_dir: Local working directory.
    :param dict opts: tag_pdf() opts, plus 'name' (output dir under
        accessibility/), 'title', 'base_sources' (lineage), 'alt_paths'
        (per-page alt-text.json paths).
    :returns: tag_pdf()'s per-PDF result shape.
    :rtype: dict
    """
    name, title = opts["name"], opts["title"]
    min_conf = opts.get("min_conf", CONFIG["accessibility"]["min_word_confidence"])
    page_opts = _page_opts(opts, flat=False)
    source_files = list(opts["base_sources"])

    local_images, words_per_page, texts = [], [], []
    ocr_stats = {"reused_ocr_pages": 0, "corrections": 0}
    uncorrected = []
    for page_no, page in enumerate(pages, start=1):
        page_words = _cached_page_words(item, page, tmp_dir, {
            **page_opts, "name": name, "page_no": page_no, "raster_opts": opts})
        local_images.append(page_words["display"])
        words_per_page.append(pdf_utils.filter_min_conf(page_words["words"], min_conf))
        texts.append(page_words["text"])
        source_files += page_words["sources"]
        ocr_stats["reused_ocr_pages"] += int(page_words["reused"])
        if page_words["changes"] is None:
            uncorrected.append(page_no)
        else:
            ocr_stats["corrections"] += page_words["changes"]
    if page_opts["correct"]:
        ocr_stats["uncorrected_pages"] = uncorrected
        if uncorrected:
            utils.warn(f"{name}: no reusable OCR + transcript for page(s) {uncorrected}; left uncorrected")

    searchable_path = os.path.join(tmp_dir, f"{pages[0]['stem']}-searchable.pdf")
    pdf_utils.build_searchable_pdf(local_images, words_per_page, searchable_path, opts={
        "dpi": opts.get("dpi", CONFIG["image"]["dpi"]), "title": title,
    })
    text_path = os.path.join(tmp_dir, f"{pages[0]['stem']}-text.txt")
    with open(text_path, "w", encoding="utf-8") as f:
        f.write("\f".join(texts) + "\n")  # form feed between pages
    searchable_sources = list(source_files)

    tag_opts = _alt_and_layouts(item, pages, tmp_dir, source_files, opts)
    return _tag_and_publish(item, pdf_tag.tag_scan_pdf, {
        **opts, **tag_opts, "tmp_dir": tmp_dir, "searchable_path": searchable_path,
        "text_path": text_path, "source_files": source_files,
        "searchable_sources": searchable_sources, "stats": ocr_stats,
    })


def _vision_image_getter(page, tmp_dir, opts):
    """A lazy, memoized resized JPEG of one page for vision calls (prep.vision_image()).

    Full rasters are too large to send; boxes are fractions, so size doesn't
    matter. Lazy so pages whose layout/figures are already cached are never
    rasterized for them.

    :param dict page: A prep.stage_pages() entry; a PDF page is rasterized if needed.
    :param str tmp_dir: Local working directory.
    :param dict opts: prep.vision_image() and rasterize opts.
    :returns: Callable returning the local image path.
    :rtype: callable
    """
    made = []

    def get():
        if not made:
            if page["kind"] == "pdf":
                prep.rasterize(page, tmp_dir, opts)
            made.append(prep.vision_image(page, tmp_dir, opts))
        return made[0]
    return get


def _page_layout(item, page, page_no, get_image, source_files, opts):
    """One page's vision layout: the cached layout.json if current, else made and cached.

    :param ItemLocation item: Resolved item location.
    :param dict page: A prep.stage_pages() entry.
    :param int page_no: The page's number in the document.
    :param callable get_image: Returns the page's vision image (see _vision_image_getter()).
    :param list[str] source_files: Lineage list; the layout read or written is appended.
    :param dict opts: 'name' (output dir under accessibility/), plus layout.page_layout() opts.
    :returns: The layout, or None when the model's output was unusable.
    :rtype: dict|None
    """
    name = opts["name"]
    layout_path = items.dest_dir(item, f"accessibility/{name}/{page_no}") + "/layout.json"
    lay = _read_json_derivative(layout_path)
    if layout.is_current(lay):
        source_files.append(layout_path)
        return lay
    lay = layout.page_layout(get_image(), opts)
    if lay is not None:
        layout_write = derivative.write(
            type=item.dest_type, collection=item.collection,
            rel_path=items.dest_rel(item, "accessibility", name, str(page_no), "layout.json"),
            data=json.dumps(lay).encode(), source_files=[page["source_path"]],
            opts={**items.dest_opts(item), "replace": True, "link_relation": LAYOUT_LINK_RELATION},
        )
        source_files.append(layout_write["path"])
    return lay


def _append_reviews(item, new_rows, opts):
    """Append newly detected figures to each source file's review CSV.

    Skipped (with a log line) for a page subset ('pages'): page ranges run in
    parallel would race on the same CSV.

    :param ItemLocation item: Resolved item location.
    :param dict new_rows: {filename: (source_path, rows)}.
    :param dict opts: Step opts.
    :returns: {filename: review CSV path}, for the files appended to.
    :rtype: dict
    """
    if new_rows and opts.get("pages"):
        utils.log(f"page subset: not adding {sum(len(r) for _, r in new_rows.values())} figure(s) to the review CSV")
        return {}
    return {filename: figures.append_review(item, filename, source_path, rows)
            for filename, (source_path, rows) in new_rows.items()}


def _alt_and_layouts(item, pages, tmp_dir, source_files, opts):
    """Read each page's alt text, plus (with 'tables') its layout and (with 'figures') its figures.

    Missing layouts and figures are made and cached, from resized page images.

    :param ItemLocation item: Resolved item location.
    :param list[dict] pages: The document's pages.
    :param str tmp_dir: Local working directory.
    :param list[str] source_files: Lineage list; read derivatives are appended.
    :param dict opts: 'name', 'alt_paths', 'tables', 'figures', plus
        layout.page_layout() and figures.describe() opts.
    :returns: {'alt': [str|None], 'layouts': list|None, 'figures': list|None}
    :rtype: dict
    """
    images = [_vision_image_getter(page, tmp_dir, opts) for page in pages]
    alt = []
    for alt_path in opts["alt_paths"]:
        alt_doc = _read_json_derivative(alt_path)
        alt.append((alt_doc or {}).get("alt") or None)
        if alt_doc:
            source_files.append(alt_path)

    layouts = None
    if opts.get("tables"):
        layouts = [_page_layout(item, page, page_no, get_image, source_files, opts)
                   for page_no, (page, get_image) in enumerate(zip(pages, images), start=1)]
    specs = _figure_specs(item, pages, images, alt, opts) if opts.get("figures") else None
    return {"alt": alt, "layouts": layouts, "figures": specs}


def _figure_specs(item, pages, images, alt, opts):
    """Per-page figure specs for the tagger, detecting pages not yet done.

    Newly detected figures are appended to each source file's review CSV.

    :param ItemLocation item: Resolved item location.
    :param list[dict] pages: The document's pages.
    :param list[callable] images: Per-page vision image getters (see _vision_image_getter()).
    :param list alt: Per-page alt text (one page: reused for its main figure).
    :param dict opts: figures.describe() opts.
    :rtype: list[list[dict]]
    """
    fig_opts = {k: v for k, v in opts.items() if k not in ("figures", "alt", "layouts")}
    reviews, new_rows, specs = {}, {}, []
    for page, image in zip(pages, images):
        filename = page["filename"]
        if filename not in reviews:
            reviews[filename] = figures.read_review(item, filename)
        page_alt = alt[0] if len(pages) == 1 else None
        figs, fresh = figures.page_figures(item, page, image, {
            **fig_opts, "review": reviews[filename], "page_alt": page_alt})
        if fresh:
            new_rows.setdefault(filename, (page["source_path"], []))[1].extend(
                dict(f, page=page["page_no"] or 1) for f in figs)
        specs.append(figures.for_tagger(figs, keep_text=bool(opts.get("comic"))))
    _append_reviews(item, new_rows, opts)
    return specs


def _tag_and_publish(item, tagger, opts):
    """Tag a searchable PDF, validate it, and publish the document's three outputs.

    :param ItemLocation item: Resolved item location.
    :param tagger: pdf_tag.tag_scan_pdf or pdf_inplace.tag_pdf_inplace.
    :param dict opts: Step opts plus 'tmp_dir', 'searchable_path', 'text_path',
        'source_files', 'searchable_sources', 'stats', 'alt', 'layouts',
        'figures' (per-page specs or None).
    :rtype: dict
    """
    name = opts["name"]
    tagged_path = os.path.splitext(opts["searchable_path"])[0] + "-tagged.pdf"
    stats = tagger(opts["searchable_path"], tagged_path, opts["title"], {
        "alt": opts["alt"], "layouts": opts["layouts"], "figures": opts.get("figures"),
        "lang": opts.get("lang", "en-US"),
        "strict": opts.get("strict", False),
        "lookahead": opts.get("lookahead", pdf_tag.DEFAULT_LOOKAHEAD),
        "paragraphs": bool(opts.get("paragraphs")),
    })

    compliance = {}
    if opts.get("validate", True):
        compliance = pdf_tag.validate_ua(tagged_path, opts={"verapdf": CONFIG["accessibility"]["verapdf_bin"]})

    out_dir = ("accessibility", name)
    searchable_sources = opts["searchable_sources"]
    return {
        **stats, **compliance, **opts["stats"],
        "path": _publish_file(item, tagged_path, (*out_dir, "tagged.pdf"),
                              opts["source_files"], TAGGED_PDF_LINK_RELATION),
        "searchable_path": _publish_file(item, opts["searchable_path"], (*out_dir, "searchable.pdf"),
                                         searchable_sources, SEARCHABLE_PDF_LINK_RELATION),
        "text_path": _publish_file(item, opts["text_path"], (*out_dir, "text.txt"),
                                   searchable_sources, DOCUMENT_TEXT_LINK_RELATION),
    }


def _embed_fonts(pdf_path, tmp_dir, stats):
    """Rewrite a PDF with Ghostscript when it uses unembedded fonts.

    :param str pdf_path: Local PDF.
    :param str tmp_dir: Local working directory.
    :param dict stats: Result stats; gets 'fonts_embedded' or 'fonts_not_embedded'.
    :returns: The PDF to tag (the rewrite, or the original).
    :rtype: str
    """
    missing = pdf_inplace.unembedded_fonts(pdf_path)
    if not missing:
        return pdf_path
    embedded = os.path.splitext(pdf_path)[0] + "-embedded.pdf"
    if pdf_inplace.embed_fonts(pdf_path, embedded, {"gs": CONFIG["accessibility"]["gs_bin"]}):
        stats["fonts_embedded"] = missing
        return embedded
    utils.warn(f"{os.path.basename(pdf_path)}: fonts not embedded (fails PDF/UA): {', '.join(missing)}")
    stats["fonts_not_embedded"] = missing
    return pdf_path


def _figure_alt(alt, long_desc):
    """A figure's /Alt text: the alt, then its long description.

    :rtype: str
    """
    alt, long_desc = (alt or "").strip(), (long_desc or "").strip()
    return f"{alt} {long_desc}".strip() if alt and long_desc else alt


def _keep_existing_tags(item, pages, tmp_dir, opts):
    """Keep a PDF's own tags when they are sound, adding only what they lack.

    Kept when existing_tags.inspect() finds no blocking problem, every font
    is embedded (embedding rewrites the file and drops its tags) and the
    finished file validates. A file that still fails validation is rebuilt
    by the caller, unless the only gap is figure alt text with the figures
    step off — rebuilding without figures would not fill it either.

    :param ItemLocation item: Resolved item location.
    :param list[dict] pages: stage_pages() entries of one PDF, every page with text.
    :param str tmp_dir: Local working directory.
    :param dict opts: _build_inplace_document() opts.
    :returns: (result or None, info) — result is tag_pdf()'s per-PDF shape
        when the tags were kept; info is {'found', 'kept', 'problems' ([str]),
        'figures', 'figures_without_alt'} for the result either way.
    :rtype: tuple
    """
    name, title = opts["name"], opts["title"]
    src = pages[0]["pdf_path"]
    report = existing_tags.inspect(src)
    info = {"found": report["tagged"], "kept": False,
            "problems": [p["detail"] for p in report["problems"]],
            "figures": report["figures"], "figures_without_alt": report["figures_without_alt"]}
    if not report["tagged"]:
        return None, info
    utils.log(f"{name}: {existing_tags.summary(report)}")
    if not report["usable"]:
        return None, info
    if opts.get("embed_fonts", True):
        missing = pdf_inplace.unembedded_fonts(src)
        if missing:
            info["problems"] = [f"fonts are not embedded ({', '.join(missing)}); embedding them drops the tags"]
            utils.log(f"{name}: existing tags replaced: {info['problems'][0]}")
            return None, info

    want_figures = bool(opts.get("figures")) and report["figures_without_alt"] > 0
    source_files = list(opts["base_sources"])
    specs = None
    if want_figures:
        specs = _alt_and_layouts(item, pages, tmp_dir, source_files, {**opts, "tables": False})["figures"]
    fig_opts = {k: v for k, v in opts.items() if k not in ("figures", "alt", "layouts")}
    blocks = {}

    def describe(page_index, bbox):
        page = pages[page_index]
        if page_index not in blocks:
            blocks[page_index] = figures.page_text_blocks(page)
        try:
            crop = figures.source_crop(page, None, bbox)
            alt, long_desc, _ = figures.describe(crop, "figure", "", {
                **fig_opts, "page": (page["page_no"] or 1, page["count"] or 1),
                "nearby": figures.nearby_text(blocks[page_index], {"bbox": bbox, "caption": "", "label": ""}),
            })
        except (ValueError, RuntimeError) as e:
            utils.warn(f"{name} page {page_index + 1}: existing figure not described: {e}")
            return ""
        return _figure_alt(alt, long_desc)

    kept_path = os.path.join(tmp_dir, f"{pages[0]['stem']}-kept.pdf")
    stats = existing_tags.complete(src, kept_path, title, {
        "lang": opts.get("lang", "en-US"), "figures": specs,
        "describe": describe if want_figures else None,
    })
    compliance = {}
    if opts.get("validate", True):
        compliance = pdf_tag.validate_ua(kept_path, opts={"verapdf": CONFIG["accessibility"]["verapdf_bin"]})
    missing_alt = stats["figures_without_alt"]
    alt_gap_only = missing_alt > 0 and not opts.get("figures")
    failed = (not compliance["compliant"]) if compliance else missing_alt > 0
    if failed and not alt_gap_only:
        why = (f"{compliance['failed_rules']} PDF/UA rule(s) still fail with the existing tags kept"
               if compliance else f"{missing_alt} existing figure(s) could not be given alt text")
        info["problems"] = [why]
        utils.log(f"{name}: existing tags replaced: {why}")
        return None, info
    if alt_gap_only:
        utils.warn(f"{name}: existing tags kept, but {missing_alt} figure(s) have no alt text; "
                   "run with the figures step to describe them")

    info.update(kept=True, figures_without_alt=missing_alt)
    searchable_path = os.path.join(tmp_dir, f"{pages[0]['stem']}-searchable.pdf")
    shutil.copyfile(src, searchable_path)  # already searchable: every page has text
    text_path = os.path.join(tmp_dir, f"{pages[0]['stem']}-text.txt")
    with open(text_path, "w", encoding="utf-8") as f:
        f.write("\f".join(pdf_inplace.page_texts(src)) + "\n")  # form feed between pages

    def keep(_src, dest, _title, _opts):
        os.replace(kept_path, dest)
        return stats

    utils.log(f"{name}: existing tags kept ({stats['alt_added']} figure(s) given alt text)")
    return _tag_and_publish(item, keep, {
        **opts, "alt": None, "layouts": None, "figures": None, "validate": False,
        "tmp_dir": tmp_dir, "searchable_path": searchable_path, "text_path": text_path,
        "source_files": source_files, "searchable_sources": list(opts["base_sources"]),
        "stats": {**compliance, "mode": "inplace", "ocr_pages": 0, "reused_ocr_pages": 0,
                  "corrections": 0, "existing_tags": info},
    }), info


def _build_inplace_document(item, pages, tmp_dir, opts):
    """Tag one PDF in place: original pages kept, OCR text added to scan pages.

    Pages with extractable text keep it; pages without get an invisible OCR
    layer from a non-deskewed render so its boxes match the page.

    :param ItemLocation item: Resolved item location.
    :param list[dict] pages: stage_pages() entries of one PDF, unrasterized.
    :param str tmp_dir: Local working directory.
    :param dict opts: _build_document() opts plus 'text_flags' (one bool per
        page), 'embed_fonts' (bool, default True) and 'keep_tags' (bool,
        default True — keep the PDF's own tags when they are sound, see
        _keep_existing_tags()).
    :returns: tag_pdf()'s per-PDF result shape, plus 'mode': 'inplace',
        'ocr_pages' (pages given an OCR layer) and, for a PDF that arrived
        tagged, 'existing_tags' ({'found', 'kept', 'problems', ...}).
    :rtype: dict
    """
    name, title = opts["name"], opts["title"]
    min_conf = opts.get("min_conf", CONFIG["accessibility"]["min_word_confidence"])
    page_opts = _page_opts(opts, flat=True)
    tesseract_opts = page_opts["tesseract_opts"]
    stats = {"mode": "inplace", "ocr_pages": 0, "reused_ocr_pages": 0, "corrections": 0}
    if opts.get("keep_tags", True) and all(opts["text_flags"]):
        kept, existing = _keep_existing_tags(item, pages, tmp_dir, opts)
        if kept is not None:
            return kept
        if existing["found"]:
            stats["existing_tags"] = existing
    source_files = list(opts["base_sources"])

    working = pages[0]["pdf_path"]
    if opts.get("embed_fonts", True):
        working = _embed_fonts(working, tmp_dir, stats)

    texts = pdf_inplace.page_texts(working)
    widths = pdf_inplace.page_widths(working)
    scale = 1.0 / prep.geometry_opts(tesseract_opts)["size"]
    layers, uncorrected = {}, []
    for index, (page, has_text) in enumerate(zip(pages, opts["text_flags"])):
        if has_text:
            continue
        page_words = _cached_page_words(item, page, tmp_dir, {
            **page_opts, "name": name, "page_no": index + 1, "raster_opts": tesseract_opts})
        layers[index] = {"words": pdf_utils.filter_min_conf(page_words["words"], min_conf),
                         "scale": widths[index] * scale}
        texts[index] = page_words["text"]
        source_files += page_words["sources"]
        stats["ocr_pages"] += 1
        stats["reused_ocr_pages"] += int(page_words["reused"])
        if page_words["changes"] is None:
            uncorrected.append(index + 1)
        else:
            stats["corrections"] += page_words["changes"]
    if page_opts["correct"]:
        stats["uncorrected_pages"] = uncorrected

    searchable_path = os.path.join(tmp_dir, f"{pages[0]['stem']}-searchable.pdf")
    pdf_utils.add_text_layer(working, searchable_path, layers, {"title": title})
    text_path = os.path.join(tmp_dir, f"{pages[0]['stem']}-text.txt")
    with open(text_path, "w", encoding="utf-8") as f:
        f.write("\f".join(texts) + "\n")  # form feed between pages
    searchable_sources = list(source_files)

    tag_opts = _alt_and_layouts(item, pages, tmp_dir, source_files, opts)
    return _tag_and_publish(item, pdf_inplace.tag_pdf_inplace, {
        **opts, **tag_opts, "tmp_dir": tmp_dir, "searchable_path": searchable_path,
        "text_path": text_path, "source_files": source_files,
        "searchable_sources": searchable_sources, "stats": stats,
    })


def tag_pdf(target, opts={}):
    """Assemble a searchable, PDF/UA-1-tagged PDF for every PDF binary in an item.

    Reuses the `ocr` step's hOCR when it was made with the same geometry
    settings, else builds its own OCR-prep image and runs Tesseract. The PDF
    embeds the unbinarized render (prep.display_image()). Publishes
    tagged.pdf, searchable.pdf and text.txt under accessibility/<pdf>/. Alt text
    (generate_alt_text's output) and, with opts['tables'], a vision-generated
    layout (layout.page_layout(), cached as its own derivative) are read back
    if present and used to enrich tagging — neither is a hard prerequisite.

    :param str|digtk.lib.items.ItemLocation target: Item ARK, 'cask:/workspace/...'
        item path, or a resolved location — see digtk.lib.items.resolve_target().
    :param dict opts: 'lang' (str, default 'en-US' — the *document* language
        for pdf_tag.tag_scan_pdf, e.g. 'en-US'; NOT Tesseract's language code,
        see below), 'strict' (bool, default False), 'lookahead' (int, default
        pdf_tag.DEFAULT_LOOKAHEAD), 'tables' (bool, default False — enables
        the per-page vision layout pass), 'paragraphs' (bool, default False —
        one /P per layout text block; needs 'tables'), 'validate' (bool, default True —
        run veraPDF on the tagged PDF), 'dpi' (float, default
        CONFIG["image"]["dpi"] — pixel->point scale for the OCR-prep images'
        word geometry, forwarded to build_searchable_pdf, run_tesseract and
        image_magick.prep_ocr), 'enhance' (None|'auto'|'gray' — contrast
        boost for the OCR render, see image_magick.prep_ocr()), 'min_conf' (float, default
        CONFIG["accessibility"]["min_word_confidence"] — drop words below
        this hOCR confidence (0-100) from the searchable-PDF text layer
        instead of baking in obviously-wrong low-confidence guesses; see
        pdf_utils.hocr_words()), plus anything else
        digtk.lib.ocr_utils.run_tesseract() accepts (psm/oem/timeout) — its
        own 'lang' (a Tesseract language code like 'eng', a different thing
        from this opts['lang']) is deliberately never forwarded and always
        resolves to CONFIG["ocr"]["lang"] instead. 'files' (set[str], optional)
        limits the run to those PDF filenames. 'reuse_ocr' (bool, default
        True); 'correct' (bool, default False — use ocr.corrected_words()
        on pages with reused OCR and a transcript). 'figures' (bool — tag
        in-page figures, detecting pages not yet done; see figures.py);
        'geometry' ('tesseract' default, or 'qwen' for handwriting — the
        text layer from vision line boxes). 'mode' ('auto' default —
        in place when any page has extractable text, else rebuild, and a PDF
        whose own tags are sound keeps them; 'inplace' and 'rebuild' always
        write new tags); 'embed_fonts' (bool, default True — in place only).
    :returns: {"status": "success", "ark": str|None, "item": str (see
        items.item_id()), "pdfs": {filename: {**tag_scan_pdf stats,
        **validate_ua result (if opts['validate']), "path": "cask:/...",
        "searchable_path", "text_path", "reused_ocr_pages" (int),
        "corrections" (int), "uncorrected_pages" ([int], with 'correct')}}}
    :rtype: dict
    :raises LookupError: If the target doesn't resolve to an item.
    :raises ValueError: If the item has no PDF binaries.
    """
    item = items.resolve_target(target)
    _, pdf_paths = prep.partition_by_format(item.bronze_binary_paths)
    if not pdf_paths:
        raise ValueError(f"no PDF binaries found among this item's sources: {item.bronze_binary_paths}")

    metadata = items.metadata_for(item)

    files = opts.get("files")
    pdfs = {}
    for path in pdf_paths:
        filename = os.path.basename(path)
        if not files or filename in files:
            skipped = _skip_if_built(item, filename, opts)
            if skipped:
                pdfs[filename] = skipped
    todo = {os.path.basename(p) for p in pdf_paths if not files or os.path.basename(p) in files} - set(pdfs)
    if not todo:
        return {"status": "success", "ark": item.ark, "item": items.item_id(item), "pdfs": pdfs}

    _check_geometry(opts)
    _check_mode(opts)
    with tempfile.TemporaryDirectory() as tmp_dir:
        pages_by_pdf = {}
        stage_opts = {"formats": {"pdf"}, "files": todo if pdfs else files, "rasterize": False}
        for page in prep.stage_pages(item, tmp_dir, opts=stage_opts):
            pages_by_pdf.setdefault(page["source_path"], []).append(page)

        for source_path, pages in pages_by_pdf.items():
            filename = pages[0]["filename"]
            alt_paths = [items.dest_dir(item, f"accessibility/{filename}/{page['page_no']}") + "/alt-text.json"
                         for page in pages]
            doc_opts = {
                **opts, "name": filename, "title": metadata.get("title") or item.ark or pages[0]["stem"],
                "base_sources": [source_path] + _sidecar_sources(item), "alt_paths": alt_paths,
            }
            inplace, text_flags = _document_mode(pages, opts)
            if inplace:
                utils.log(f"{filename}: tagging in place ({sum(text_flags)}/{len(pages)} page(s) with text)")
                # only auto weighs the PDF's own tags; naming a mode forces new ones
                pdfs[filename] = _build_inplace_document(item, pages, tmp_dir, {
                    **doc_opts, "text_flags": text_flags, "keep_tags": opts.get("mode", "auto") == "auto"})
                continue
            # pages are rasterized as needed (see _cached_page_words())
            pdfs[filename] = {**_build_document(item, pages, tmp_dir, doc_opts), "mode": "rebuild"}

    return {"status": "success", "ark": item.ark, "item": items.item_id(item), "pdfs": pdfs}


def prepare_tag_pdf_pages(target, opts={}):
    """Do tag_pdf()'s per-page work for some or all pages, caching each page's results.

    For each page of each PDF binary, with the same mode decision as tag_pdf()
    (see _document_mode()): the text layer (_cached_page_words() — skipped for
    pages with text when tagging in place), with opts['tables'] the vision
    layout (_page_layout()), and with opts['figures'] the page's figures
    (figures.page_figures()). A later tag_pdf() with the same opts finds all of
    it cached and only assembles, tags and validates — so page ranges can run
    in separate processes first (see digtk.models.remediation). Anything not
    cached (a failed page) is simply done by tag_pdf() itself. A PDF whose own
    tags tag_pdf() will likely keep is skipped (see likely_keeps_existing_tags()).

    :param str|digtk.lib.items.ItemLocation target: Item ARK, 'cask:/workspace/...'
        item path, or a resolved location — see digtk.lib.items.resolve_target().
    :param dict opts: tag_pdf()'s opts, plus 'pages' (set[int], optional —
        only these page numbers of each PDF; new figures are then not added
        to the review CSV, see _append_reviews()).
    :returns: {"status": "success"|"partial", "ark", "item",
        "pdfs": {filename: {"pages": {page_no_str: {"text_layer": "cached"|"built"|
            "page has text", "layout": bool (with 'tables'), "figures": int (with
            'figures')}}} or {"skipped": reason, ...paths}},
        "failed": [{"file", "page", "stage": "tag-pdf-pages", "error"}]}
    :rtype: dict
    :raises LookupError: If the target doesn't resolve to an item.
    :raises ValueError: If the item has no PDF binaries, or on a bad mode/geometry.
    :raises RuntimeError: If every page failed.
    """
    item = items.resolve_target(target)
    _, pdf_paths = prep.partition_by_format(item.bronze_binary_paths)
    if not pdf_paths:
        raise ValueError(f"no PDF binaries found among this item's sources: {item.bronze_binary_paths}")
    _check_geometry(opts)
    _check_mode(opts)
    metadata = items.metadata_for(item)
    files = opts.get("files")

    pdfs, failed, todo = {}, [], set()
    for path in pdf_paths:
        filename = os.path.basename(path)
        if files and filename not in files:
            continue
        skipped = _skip_if_built(item, filename, opts)
        if skipped:
            pdfs[filename] = skipped
        else:
            todo.add(filename)
    result = {"status": "success", "ark": item.ark, "item": items.item_id(item), "pdfs": pdfs, "failed": failed}
    if not todo:
        return result

    with tempfile.TemporaryDirectory() as tmp_dir:
        pages_by_pdf = {}
        stage_opts = {"formats": {"pdf"}, "files": todo, "pages": opts.get("pages"), "rasterize": False}
        for page in prep.stage_pages(item, tmp_dir, opts=stage_opts):
            pages_by_pdf.setdefault(page["source_path"], []).append(page)

        for pages in pages_by_pdf.values():
            filename = pages[0]["filename"]
            inplace, text_flags = _document_mode(pages, opts)
            if inplace and likely_keeps_existing_tags(pages[0]["pdf_path"], {**opts, "text_flags": text_flags}):
                utils.log(f"{filename}: existing tags are sound; tag-pdf keeps them, no page work to do")
                pdfs[filename] = {"skipped": "existing tags are sound; tag-pdf keeps them"}
                continue
            page_opts = _page_opts(opts, flat=inplace)
            doc_opts = {**opts, "name": filename,
                        "title": metadata.get("title") or item.ark or pages[0]["stem"]}
            review = figures.read_review(item, filename) if opts.get("figures") else {}
            new_rows = {}
            for page in pages:
                label = f"{filename} page {page['page_no']}/{page['count']}"
                utils.log(f"{label}: preparing tag-pdf page...")
                try:
                    page_result = _prepare_page(item, page, tmp_dir, {
                        **doc_opts, "page_opts": page_opts, "inplace": inplace,
                        "has_text": inplace and text_flags[page["page_no"] - 1],
                        "review": review, "new_rows": new_rows,
                    })
                except Exception as e:  # noqa: BLE001 — skip just this page; tag_pdf() redoes it
                    utils.warn(f"{label}: tag-pdf page prep failed, skipping page: {e}")
                    failed.append({"file": filename, "page": page["page_no"], "stage": "tag-pdf-pages",
                                   "error": str(e)})
                    continue
                pdfs.setdefault(filename, {"pages": {}})["pages"][str(page["page_no"])] = page_result
            _append_reviews(item, new_rows, opts)

    staged = sum(len(p) for p in pages_by_pdf.values())
    if staged and len(failed) == staged:
        raise RuntimeError(f"tag-pdf page prep failed for all {staged} page(s): {failed[0]['error']}")
    if failed:
        result["status"] = "partial"
    return result


def likely_keeps_existing_tags(pdf_path, opts={}):
    """Whether tag_pdf() will probably keep this PDF's own tags (see _keep_existing_tags()).

    Runs only _keep_existing_tags()' cheap checks: auto mode, every page has
    text, existing_tags.inspect() finds usable tags, and no font needs
    embedding. tag_pdf() can still reject the tags afterwards (veraPDF fails
    with them kept), so callers that skip per-page work on a True answer must
    check the tag_pdf() result's 'existing_tags' and redo it (see
    digtk.models.remediation.finish()).

    :param str pdf_path: Local copy of the PDF.
    :param dict opts: tag_pdf() opts, plus 'text_flags' (list[bool], optional —
        one per page of the whole PDF, see _document_mode(); read from the PDF
        when not given).
    :returns: True when the existing tags would be kept.
    :rtype: bool
    """
    if opts.get("mode", "auto") != "auto":
        return False
    text_flags = opts.get("text_flags")
    if text_flags is None:
        text_flags = pdf_inplace.text_pages(pdf_path)
    if not text_flags or not all(text_flags):
        return False
    report = existing_tags.inspect(pdf_path)
    if not (report["tagged"] and report["usable"]):
        return False
    return not (opts.get("embed_fonts", True) and pdf_inplace.unembedded_fonts(pdf_path))


def _prepare_page(item, page, tmp_dir, opts):
    """prepare_tag_pdf_pages()'s work for one page.

    :param ItemLocation item: Resolved item location.
    :param dict page: A prep.stage_pages() PDF entry.
    :param str tmp_dir: Local working directory.
    :param dict opts: Step opts plus 'name', 'title', 'page_opts' (_page_opts()),
        'inplace' (bool), 'has_text' (bool — page keeps its own text),
        'review' (read_review() rows) and 'new_rows' (dict, updated in place
        with freshly detected figures — see _append_reviews()).
    :returns: The page's prepare_tag_pdf_pages() entry.
    :rtype: dict
    """
    page_result = {}
    if opts["has_text"]:
        page_result["text_layer"] = "page has text"
    else:
        page_opts = opts["page_opts"]
        # Same raster opts as tag_pdf(): its in-place path rasterizes with the Tesseract opts.
        raster_opts = page_opts["tesseract_opts"] if opts["inplace"] else opts
        words = _cached_page_words(item, page, tmp_dir, {
            **page_opts, "name": opts["name"], "page_no": page["page_no"], "raster_opts": raster_opts})
        page_result["text_layer"] = "cached" if words["cached"] else "built"

    get_image = _vision_image_getter(page, tmp_dir, opts)
    if opts.get("tables"):
        page_result["layout"] = _page_layout(item, page, page["page_no"], get_image, [], opts) is not None
    if opts.get("figures"):
        # As _figure_specs(): a one-page document's alt text names its main figure.
        page_alt = None
        if page["count"] == 1:
            alt_path = items.dest_dir(item, f"accessibility/{opts['name']}/{page['page_no']}") + "/alt-text.json"
            page_alt = (_read_json_derivative(alt_path) or {}).get("alt") or None
        fig_opts = {k: v for k, v in opts.items()
                    if k not in ("figures", "page_opts", "inplace", "has_text", "review", "new_rows")}
        figs, fresh = figures.page_figures(item, page, get_image, {
            **fig_opts, "review": opts["review"], "page_alt": page_alt})
        if fresh:
            opts["new_rows"].setdefault(page["filename"], (page["source_path"], []))[1].extend(
                dict(f, page=page["page_no"]) for f in figs)
        page_result["figures"] = len(figs)
    return page_result


# build_pdf()'s output dir under accessibility/.
DOCUMENT_NAME = "document"


def build_pdf(target, opts={}):
    """Build an item's page images into one searchable, PDF/UA-1-tagged PDF.

    Pages are the item's image binaries in natural filename order. Each page
    goes through the same OCR reuse, correction and tagging as tag_pdf().

    :param str|digtk.lib.items.ItemLocation target: Item ARK, 'cask:/workspace/...'
        item path, or a resolved location — see digtk.lib.items.resolve_target().
    :param dict opts: tag_pdf() opts ('files' is ignored: the document is
        always the whole item), plus 'skip_existing' (bool).
    :returns: {"status": "success", "ark", "item", "document": {tag_pdf()'s
        per-PDF result shape, or {"skipped": reason, ...paths}}}
    :rtype: dict
    :raises LookupError: If the target doesn't resolve to an item.
    :raises ValueError: If the item has no image binaries.
    """
    _check_geometry(opts)
    item = items.resolve_target(target)
    image_paths, _ = prep.partition_by_format(item.bronze_binary_paths)
    if not image_paths:
        raise ValueError(f"no image binaries found among this item's sources: {item.bronze_binary_paths}")
    result = {"status": "success", "ark": item.ark, "item": items.item_id(item)}
    skipped = _skip_if_built(item, DOCUMENT_NAME, opts)
    if skipped:
        return {**result, "document": skipped}

    metadata = items.metadata_for(item)
    multi = len(image_paths) > 1
    with tempfile.TemporaryDirectory() as tmp_dir:
        pages = prep.stage_pages(item, tmp_dir, opts={"formats": {"image"}})
        pages.sort(key=lambda p: prep.natural_key(p["filename"]))
        alt_dir = items.dest_dir(item, "accessibility")
        alt_paths = [f"{alt_dir}/{prep.output_name(p['stem'], 'alt-text.json', multi)}" for p in pages]
        utils.log(f"Building {len(pages)} page(s) into one PDF")
        result["document"] = _build_document(item, pages, tmp_dir, {
            **{k: v for k, v in opts.items() if k != "files"},
            "name": DOCUMENT_NAME, "title": metadata.get("title") or item.ark or items.item_id(item),
            "base_sources": [p["source_path"] for p in pages] + _sidecar_sources(item),
            "alt_paths": alt_paths,
        })
    return result


def detect_figures(target, opts={}):
    """Detect and describe the figures on every image and PDF page of an item.

    Writes figures.json and a crop per figure for each page, and appends new
    pages to each source file's figure-review.csv. Pages already cached or
    reviewed cost nothing.

    :param str|digtk.lib.items.ItemLocation target: Item ARK, 'cask:/workspace/...'
        item path, or a resolved location — see digtk.lib.items.resolve_target().
    :param dict opts: figures.describe() opts (collection_context,
        transcribe_text, max_alt_chars, ...), 'vision_width' (see
        prep.vision_image()), 'files' (set[str], optional), 'pages' (set[int],
        optional — only these PDF page numbers; the review CSV is then left
        alone, since parallel page runs would race on it — see _append_reviews()).
    :returns: {"status": "success"|"partial", "ark", "item",
        "files": {filename: {"pages": {page_no_str: {"figures": int,
            "tagged": int, "fresh": bool}}, "review_path": str|None}},
        "failed": [{"file", "page", "stage": "figures", "error"}]}
    :rtype: dict
    :raises LookupError: If the target doesn't resolve to an item.
    :raises ValueError: If the item has no image or PDF binaries.
    :raises RuntimeError: If every page failed.
    """
    item = items.resolve_target(target)
    image_paths, pdf_paths = prep.partition_by_format(item.bronze_binary_paths)
    if not image_paths and not pdf_paths:
        raise ValueError(f"no image or PDF binaries found among this item's sources: {item.bronze_binary_paths}")
    metadata = items.metadata_for(item)
    fig_opts = {**opts, "title": metadata.get("title") or item.ark or items.item_id(item)}

    files, failed, new_rows = {}, [], {}
    with tempfile.TemporaryDirectory() as tmp_dir:
        pages = prep.stage_pages(item, tmp_dir, opts={"files": opts.get("files"), "pages": opts.get("pages")})
        reviews = {}
        for page in pages:
            filename = page["filename"]
            page_no = page["page_no"] or 1
            if filename not in reviews:
                reviews[filename] = figures.read_review(item, filename)
            try:
                image = prep.vision_image(page, tmp_dir, opts)
                figs, fresh = figures.page_figures(item, page, image, {**fig_opts, "review": reviews[filename]})
            except Exception as e:  # noqa: BLE001 — skip just this page
                utils.warn(f"{filename} page {page_no}: figures failed, skipping page: {e}")
                failed.append({"file": filename, "page": page["page_no"], "stage": "figures", "error": str(e)})
                continue
            utils.log(f"{filename} page {page_no}: {len(figs)} figure(s){'' if fresh else ' (cached)'}")
            if fresh:
                new_rows.setdefault(filename, (page["source_path"], []))[1].extend(
                    dict(f, page=page_no) for f in figs)
            files.setdefault(filename, {"pages": {}, "review_path": None})["pages"][str(page_no)] = {
                "figures": len(figs), "tagged": len(figures.for_tagger(figs)), "fresh": fresh,
            }

    for filename, path in _append_reviews(item, new_rows, opts).items():
        files[filename]["review_path"] = path
    if pages and not files:
        raise RuntimeError(f"figures failed for all {len(pages)} page(s): {failed[0]['error']}")
    return {"status": "partial" if failed else "success", "ark": item.ark,
            "item": items.item_id(item), "files": files, "failed": failed}
