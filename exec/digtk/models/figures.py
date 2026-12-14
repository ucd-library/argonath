"""
In-page figures for illustrated documents: find every chart, photo, diagram,
map, drawing or logo on a page, describe each one for screen-reader users,
and keep the result reviewable.

Per page: detect() finds the figures (one Samwise vision call), describe()
writes alt text for each informative one (one call per figure; charts,
diagrams and maps also get a long description, since WCAG 1.1.1 wants the
figure's information, not just its existence). page_figures() caches the
result as accessibility/<file>[/<page>]/figures.json with a crop per figure.

Coordinates: the model grounds in 0-1000 normalized page space; boxes are
converted to fractions of the page (0-1, origin top-left) straight away, so
nothing downstream depends on image size.

Review: each source file gets one accessibility/<file>/figure-review.csv
(one row per figure). A reviewer can fix alt text, mark a figure decorative,
or put reject/skip in its flag column, then upload the CSV back; its rows win
over the cache on the next run.

Ported from the digitization toolkit's figures.py.
"""
import csv
import io
import json
import re

import pymupdf

from digtk.lib import ai, derivative, fs, items, utils
from digtk.lib.schema import ARGONATH_NS
from digtk.models import alt_utils

KINDS = ("photo", "chart", "diagram", "map", "drawing", "logo", "ornament")
COMPLEX_KINDS = frozenset({"chart", "diagram", "map"})
# Figure kind -> the alt text guide's image types that apply (alt_utils.GUIDE_BY_TYPE).
_GUIDE_KINDS = {"photo": ["photo", "object"], "logo": ["drawing"], "ornament": []}
# Comics / graphic novels ('comic' opt): the art carries the story but the
# lettering is real text. Panels are described as scenes, with a long
# description, never by re-reading their balloons, and the balloon text stays
# in the reading flow (for_tagger keep_text) instead of hiding behind the
# panel's /Alt (assistive tech reads a Figure's Alt and skips its kids).
COMIC_INSTRUCTIONS = (
    "This is a panel or page of a comic / graphic novel. Speech balloons and caption "
    "boxes are provided to the reader separately as text, so do NOT quote or "
    "paraphrase them. Describe what a sighted reader sees: the setting, who is "
    "present, what they are doing, expressions and body language, and anything "
    "visually important to the story.")
WHOLE_PAGE = [0.0, 0.0, 1.0, 1.0]
_PAD = 0.008      # grow boxes by this page share
_MIN_SIDE = 0.03  # drop boxes thinner than this
_CROP_MAX_PX = 1024
# Room for a page of many small illustrations (~40 figures); a list cut off
# mid-way doesn't parse and the page would be left without figures.
_DETECT_MAX_TOKENS = 4000
# Crops come from the source PDF page where there is one, not from the page
# image detection ran on: at that image's ~1024px width a small illustration
# is ~130px across, too little for the model to describe it.
_SOURCE_DPI_MAX = 600
_ASPECT_TOLERANCE = 0.02  # page image vs PDF page: beyond this, boxes may not map
_NEARBY_MAX_CHARS = 600
_FIG_NUMBER = re.compile(r"fig(?:ure)?\.?\s*(\d+(?:[-.–]\d+)*[a-z]?)", re.IGNORECASE)
# sentence breaks, but not after the "Fig." of a citation
_SENTENCE_END = re.compile(r"(?<=[.!?])(?<!fig\.)(?<!figs\.)\s+", re.IGNORECASE)
_CAPTION_LIKE = re.compile(r"(fig(ure)?|plate|chart|map|illustration)\.?\s*\d", re.IGNORECASE)

FIGURES_LINK_RELATION = f"{ARGONATH_NS}figuresOf"
FIGURE_CROP_LINK_RELATION = f"{ARGONATH_NS}figureCropOf"
REVIEW_LINK_RELATION = f"{ARGONATH_NS}figureReviewOf"

REVIEW_FIELDS = ["page", "n", "kind", "decorative", "bbox", "caption",
                 "alt", "long_description", "flag", "notes", "crop"]

_DETECT_PROMPT = """You are preparing this document page for accessibility tagging. Find every FIGURE on the page: photographs, charts, graphs, diagrams, maps, drawings, illustrations, logos and decorative ornaments. Do NOT include data tables, running text, headings, equations or page numbers.

Small pictures count. Instruction manuals, textbooks and catalogs often place many small illustrations beside or between the paragraphs they illustrate (a step-by-step drawing, a hand signal, a part, a symbol or icon). Return EACH such picture as its own figure with its own tight box, even when the neighbouring text already explains it and even when one caption covers the whole group. Never skip a picture because it is small, repeated, or described nearby, and never merge separate pictures into one box.

For each figure return:
- "bbox": [x0, y0, x1, y1] — the figure's bounding box INCLUDING its axis labels, legend and part labels but EXCLUDING its caption and any paragraph text beside it, in 0-1000 normalized page coordinates (0,0 = top-left)
- "kind": one of "photo", "chart", "diagram", "map", "drawing", "logo", "ornament". Use "diagram" for a drawing or photo with labeled parts, callouts or flow lines (a schematic, an exploded view, a cutaway, a filled-in or blank form); a plain illustration of an action or object is a "drawing"
- "caption": the printed caption or title of this figure (e.g. "Figure 4-1 BASIC FUEL SYSTEM."), verbatim, else "". When one caption covers several figures, give it to the first of them only. Never words from a paragraph
- "label": for a figure with no caption of its own, the few words of nearby text that say what it illustrates (e.g. a paragraph's bold lead-in such as "Start the Engine"), else ""
- "decorative": true only if the figure conveys no information (an ornament, a rule, or a logo whose wording already appears as page text)

Return ONLY JSON: {"figures": [...]}. If the page has no figures: {"figures": []}"""


def _describe_prompt(kind, caption, opts):
    """Build the alt-text prompt for one figure crop.

    :param str kind: Figure kind.
    :param str caption: Its printed caption, or ''.
    :param dict opts: alt_utils.build_alt_prompt() opts, plus 'title',
        'page' ((n, total)), 'comic' (bool), 'label' (str — the nearby
        text an uncaptioned figure illustrates, see detect()) and 'nearby'
        (str — what the page's own text says about it, see nearby_text()).
    :rtype: str
    """
    comic = opts.get("comic")
    page = opts.get("page")
    page_line = f" This is on page {page[0]} of {page[1]}." if page else ""
    long_ask = (
        '\nAlso write "long_description": 2-5 sentences giving a sighted reader\'s '
        "understanding of the figure — what is plotted or depicted, axes/units, the "
        "trend or relationship, and any labeled values — so a reader who cannot see it "
        "gets the same information. Do not repeat the caption."
        if _wants_long(kind, opts) else
        '\nSet "long_description" to null, unless the figure carries labeled parts, callouts, '
        "data, form fields or steps that the alt cannot hold: then write 2-5 sentences giving "
        "that information, so a reader who cannot see it gets the same content. Do not repeat "
        "the caption.")
    nearby = "" if comic else (opts.get("nearby") or "")
    nearby_line = (f"\nWhat the page says about it (use this to understand what the figure is and "
                   f"to get it right; the reader already has this text, so do not copy its "
                   f"sentences): \"{nearby}\"" if nearby else "")
    label = opts.get("label")
    label_line = (
        f"\nNearby text it illustrates: {label}. The figure pictures that item (a signal, a step, "
        "a part, a control); it is not the item itself, and the person or thing shown is not "
        "carrying it out. Write the alt as what kind of picture it is and what it is for, then "
        "what is visibly shown: the pose, motion, arrows or parts. Pattern: \"<kind of thing> for "
        "<item>: <what the picture shows>.\" For example \"Hand signal for lower the boom: arm "
        "out, thumb pointing down.\" or \"Step 3, seating the gasket: thumbs pressing it into "
        "the groove.\"" if label else "")
    transcribe = ("If short text in the figure is central to it and legible, quote it exactly."
                  if opts.get("transcribe_text", True) and not comic
                  else "Do not transcribe visible text.")
    extra = " ".join(x for x in (opts.get("extra_instructions", ""),
                                 COMIC_INSTRUCTIONS if comic else "") if x)
    max_chars = opts.get("max_alt_chars", alt_utils.DEFAULT_MAX_ALT_CHARS)
    return f"""You are writing ADA/WCAG-compliant alternative text for a {kind} that appears inside a document page.

Collection context: {opts.get("collection_context") or "(none provided)"}
Document: {opts.get("title") or "(untitled)"}.{page_line}
Printed caption (context only — do not repeat it): {caption or "(none)"}{label_line}{nearby_line}

Follow the UC Davis Library alt text writing guide:
{alt_utils.guide_rules(_GUIDE_KINDS.get(kind, [kind]))}

Write "alt": one sentence, at most {max_chars} characters, stating the figure's essential content. Never begin with "image of", "chart of", "picture of" or similar. Give what the figure is there to tell the reader, not incidental detail (clothing, drawing style, logos on a shirt). {transcribe}
Tone: {opts.get("tone", "neutral, factual")}. Follow {opts.get("language", "en-US")} conventions. {extra}{long_ask}

Return ONLY a JSON object: {{"alt": "...", "long_description": "..." or null}}"""


def _wants_long(kind, opts):
    """Whether a figure gets a long description: charts, diagrams, maps, and every comic panel.

    :rtype: bool
    """
    return kind in COMPLEX_KINDS or bool(opts.get("comic"))


def _clamp_box(b, pad=_PAD):
    """Turn a 0-1000 model box into padded page fractions, or None if too thin.

    :rtype: list[float]|None
    """
    try:
        x0, y0, x1, y1 = (float(v) / 1000.0 for v in b)
    except (TypeError, ValueError):
        return None
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    x0, y0 = max(0.0, x0 - pad), max(0.0, y0 - pad)
    x1, y1 = min(1.0, x1 + pad), min(1.0, y1 + pad)
    if x1 - x0 < _MIN_SIDE or y1 - y0 < _MIN_SIDE:
        return None
    return [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]


def _parse_figure_list(raw):
    """The model's figure list: wrapped in {"figures": [...]}, a bare array, or one object.

    :param str raw: Model output.
    :returns: The list, or None when nothing parses.
    :rtype: list|None
    """
    for text in (raw, alt_utils._FENCE.sub(lambda m: m.group(1), raw)):
        a, b = text.find("["), text.rfind("]")
        o, c = text.find("{"), text.rfind("}")
        candidates = []
        if o >= 0 and c > o:
            candidates.append(text[o:c + 1])
        if a >= 0 and b > a and (o < 0 or a < o):
            candidates.insert(0, text[a:b + 1])
        for cand in candidates:
            try:
                data = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                figs = data.get("figures")
                if isinstance(figs, list):
                    return figs
                return [data] if ("bbox" in data or "bbox_2d" in data) else []
            if isinstance(data, list):
                return data
    return None


def detect(image, opts={}):
    """Find the figures on one page image.

    Endpoint failures propagate: silently finding no figures during an outage
    would look like a clean page.

    :param image: Page image path or ai.Image.
    :param dict opts: 'model' passed to the chat call.
    :returns: [{'bbox' (fractions), 'kind', 'caption', 'label', 'decorative'}],
        or None when the output can't be parsed (don't cache that). 'label' is
        the nearby text an uncaptioned figure illustrates: context for
        describe(), never claimed as a /Caption by the tagger.
    :rtype: list[dict]|None
    """
    chat_opts = {"image": image, "max_tokens": _DETECT_MAX_TOKENS, "temperature": 0.0}
    if opts.get("model"):
        chat_opts["model"] = opts["model"]
    figs = _parse_figure_list(ai.chat_completion(_DETECT_PROMPT, chat_opts))
    if figs is None:
        return None
    out = []
    for f in figs:
        if not isinstance(f, dict):
            continue
        box = _clamp_box(f.get("bbox") or f.get("bbox_2d"))
        if box is None:
            continue
        kind = str(f.get("kind") or "drawing").lower()
        if kind not in KINDS:
            kind = "drawing"
        caption = str(f.get("caption") or "").strip()
        label = str(f.get("label") or "").strip()
        if not caption and _CAPTION_LIKE.match(label):
            caption, label = label, ""  # a numbered caption filed as a label
        if caption and any(o["caption"] == caption for o in out):
            caption, label = "", caption  # shared caption: the first figure keeps it
        out.append({"bbox": box, "kind": kind, "caption": caption, "label": label,
                    "decorative": bool(f.get("decorative")) or kind == "ornament"})
    return out


def crop(image_path, bbox, opts={}):
    """JPEG of a page region, longest edge at most 'max_px'.

    :param str image_path: Local page image.
    :param list[float] bbox: Region in page fractions.
    :param dict opts: 'max_px' (int, default 1024).
    :rtype: ai.Image
    """
    full_px = pymupdf.Pixmap(image_path).width
    with pymupdf.open(image_path) as doc:
        page = doc[0]
        r = page.rect
        clip = pymupdf.Rect(r.x0 + bbox[0] * r.width, r.y0 + bbox[1] * r.height,
                            r.x0 + bbox[2] * r.width, r.y0 + bbox[3] * r.height)
        # page points -> source pixels (image DPI)
        native = full_px / r.width
        longest_px = max(clip.width, clip.height, 1.0) * native
        zoom = native * min(1.0, opts.get("max_px", _CROP_MAX_PX) / longest_px)
        pix = page.get_pixmap(clip=clip, matrix=pymupdf.Matrix(zoom, zoom))
        return ai.Image(data=pix.tobytes("jpeg"), mimetype="image/jpeg")


def source_crop(page, image, bbox, opts={}):
    """JPEG of a figure, from the sharpest source the page has.

    A PDF page is rendered straight from the PDF at up to _SOURCE_DPI_MAX, so
    a small illustration arrives with enough pixels to describe; an image
    page uses its staged original. Falls back to crop() of the page image
    when there is no better source, or when its shape differs from the page
    image's (the boxes were found on that image, and may not map).

    :param dict page: A prep.stage_pages() entry.
    :param str|None image: The local page image detection ran on; None when
        the box was measured on the PDF page itself, which needs a PDF page.
    :param list[float] bbox: Region in page fractions.
    :param dict opts: 'max_px' (int, default 1024).
    :rtype: ai.Image
    :raises ValueError: With no image and no renderable PDF page.
    """
    max_px = opts.get("max_px", _CROP_MAX_PX)
    try:
        seen = pymupdf.Pixmap(image) if image else None
        aspect = seen.width / seen.height if seen else None
        if page.get("kind") == "pdf" and page.get("pdf_path"):
            with pymupdf.open(page["pdf_path"]) as doc:
                pg = doc[(page.get("page_no") or 1) - 1]
                r = pg.rect
                if aspect is None or abs(r.width / r.height - aspect) <= _ASPECT_TOLERANCE * aspect:
                    clip = pymupdf.Rect(r.x0 + bbox[0] * r.width, r.y0 + bbox[1] * r.height,
                                        r.x0 + bbox[2] * r.width, r.y0 + bbox[3] * r.height)
                    zoom = min(max_px / max(clip.width, clip.height, 1.0), _SOURCE_DPI_MAX / 72.0)
                    pix = pg.get_pixmap(clip=clip, matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                    return ai.Image(data=pix.tobytes("jpeg"), mimetype="image/jpeg")
        local = page.get("local_path")
        if seen and local and local != image:
            full = pymupdf.Pixmap(local)
            if full.width > seen.width and \
                    abs(full.width / full.height - aspect) <= _ASPECT_TOLERANCE * aspect:
                return crop(local, bbox, opts)
    except Exception:  # noqa: BLE001 — an unreadable source just means the plain crop
        pass
    if not image:
        raise ValueError(f"no source to crop a figure from: {page.get('filename')}")
    return crop(image, bbox, opts)


def page_text_blocks(page):
    """The text blocks of a PDF page that has a text layer, with where they sit.

    :param dict page: A prep.stage_pages() entry.
    :returns: [(bbox in page fractions, text with whitespace collapsed)]; []
        for an image page, a scan without text, or an unreadable PDF.
    :rtype: list[tuple]
    """
    if page.get("kind") != "pdf" or not page.get("pdf_path"):
        return []
    try:
        with pymupdf.open(page["pdf_path"]) as doc:
            pg = doc[(page.get("page_no") or 1) - 1]
            r = pg.rect
            out = []
            for x0, y0, x1, y1, text, _no, block_type in pg.get_text("blocks"):
                text = " ".join(str(text).split())
                if block_type != 0 or not text:
                    continue
                out.append(([(x0 - r.x0) / r.width, (y0 - r.y0) / r.height,
                             (x1 - r.x0) / r.width, (y1 - r.y0) / r.height], text))
            return out
    except Exception:  # noqa: BLE001 — context is optional
        return []


def nearby_text(blocks, fig, max_chars=_NEARBY_MAX_CHARS):
    """What the page's own text says about a figure, as context for describe().

    Two sources, both exact rather than guessed from geometry: the paragraph
    that starts with the figure's label (the nearest one, when several match),
    and every sentence that cites its figure number ("see Fig. 4-1").

    :param list[tuple] blocks: page_text_blocks() result.
    :param dict fig: A detect() record ('bbox', 'caption', 'label').
    :param int max_chars: Cap on the returned text.
    :returns: The text, or '' when the page says nothing findable about it.
    :rtype: str
    """
    parts = []
    label = " ".join((fig.get("label") or "").split()).rstrip(":.").lower()
    if label:
        cx, cy = (fig["bbox"][0] + fig["bbox"][2]) / 2, (fig["bbox"][1] + fig["bbox"][3]) / 2
        hits = [(abs((b[0] + b[2]) / 2 - cx) + abs((b[1] + b[3]) / 2 - cy), text)
                for b, text in blocks if label in text.lower()]
        if hits:
            text = min(hits)[1]
            parts.append(text[text.lower().index(label):][:max_chars])
    caption = " ".join((fig.get("caption") or "").split())
    if not caption:
        # one caption over a group of small pictures says what they all are
        above = [(fig["bbox"][1] - b[1], text) for b, text in blocks
                 if _CAPTION_LIKE.match(text) and b[1] <= fig["bbox"][1]]
        if above:
            parts.insert(0, f"[Caption for the group this figure belongs to: {min(above)[1][:200]}]")
    number = _FIG_NUMBER.search(caption)
    if number:
        cites = re.compile(rf"fig(?:ure|s)?\.?\s*{re.escape(number.group(1))}(?![\d-])", re.IGNORECASE)
        for _b, text in blocks:
            for sentence in _SENTENCE_END.split(text):
                if cites.search(sentence) and not caption.lower().startswith(sentence.lower()[:20]) \
                        and sentence not in parts:
                    parts.append(sentence)
    return " ".join(parts)[:max_chars].strip()


def describe(crop_image, kind, caption, opts={}):
    """Write alt text (and, for charts/diagrams/maps, a long description) for one figure.

    Model-output problems become flags, never exceptions.

    :param ai.Image crop_image: The figure crop.
    :param str kind: Figure kind.
    :param str caption: Its printed caption, or ''.
    :param dict opts: _describe_prompt() opts, plus 'model'.
    :returns: (alt, long_description_or_None, flags)
    :rtype: tuple
    """
    prompt = _describe_prompt(kind, caption, opts)
    chat_opts = {"image": crop_image, "max_tokens": 700, "temperature": 0.0}
    if opts.get("model"):
        chat_opts["model"] = opts["model"]
    try:
        obj = alt_utils.parse_model_json(ai.chat_completion(prompt, chat_opts))
    except ValueError:
        return "", None, ["ERROR:unparseable-model-output"]
    alt = (obj.get("alt") or "").strip()
    long_desc = alt_utils._optional_text(obj.get("long_description"))
    flags = alt_utils.validate_alt(alt, opts)
    if "TOO_LONG" in flags:
        max_chars = opts.get("max_alt_chars", alt_utils.DEFAULT_MAX_ALT_CHARS)
        retry = prompt + (f"\n\nYour previous alt was too long: {alt!r}\nRewrite it as one "
                          f"sentence under {max_chars} characters. "
                          'Return ONLY {"alt": "...", "long_description": null}')
        try:
            shorter = (alt_utils.parse_model_json(ai.chat_completion(retry, {**chat_opts, "max_tokens": 200}))
                       .get("alt") or "").strip()
            if shorter:
                alt, flags = shorter, alt_utils.validate_alt(shorter, opts)
        except (ValueError, RuntimeError):
            pass  # keep the long one, flagged
    if _wants_long(kind, opts) and not long_desc:
        flags.append("NO_LONG_DESCRIPTION")
    return alt, long_desc, flags


def for_tagger(figs, keep_text=False):
    """The figures pdf_tag should tag: informative ones with something to say.

    :param list[dict] figs: page_figures() records.
    :param bool keep_text: Comics: the figure claims neither the words inside
        its box nor a caption line, so lettering stays readable text.
    :returns: [{'bbox', 'alt' (alt plus long description), 'caption', 'kind', 'keep_text'}]
    :rtype: list[dict]
    """
    out = []
    for f in figs:
        if f.get("decorative") or _rejected(f.get("flag")):
            continue
        alt = (f.get("alt") or "").strip()
        if not alt:
            continue  # nothing honest to say
        long_desc = (f.get("long_description") or "").strip()
        out.append({"bbox": f["bbox"], "alt": f"{alt} {long_desc}".strip() if long_desc else alt,
                    "caption": "" if keep_text else (f.get("caption") or ""),
                    "kind": f.get("kind", ""), "keep_text": keep_text})
    return out


def _rejected(flag):
    """True when the reviewer put reject or skip anywhere in the flag cell.

    :rtype: bool
    """
    tokens = re.split(r"[;,\s]+", (flag or "").lower())
    return any(t in ("reject", "skip") for t in tokens)


def review_rows_text(rows, header=True):
    """CSV text for figure records, one row each.

    :param list[dict] rows: page_figures() records plus 'page'.
    :param bool header: Include the header row.
    :rtype: str
    """
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=REVIEW_FIELDS)
    if header:
        w.writeheader()
    for r in rows:
        flags = r.get("flags")
        w.writerow({
            "page": r["page"], "n": r.get("n", 1), "kind": r.get("kind", ""),
            "decorative": "y" if r.get("decorative") else "",
            "bbox": " ".join(f"{v:.4f}" for v in r["bbox"]), "caption": r.get("caption", ""),
            "alt": r.get("alt", ""), "long_description": r.get("long_description") or "",
            "flag": ";".join(flags) if isinstance(flags, list) else (r.get("flag") or ""),
            "notes": r.get("notes", ""), "crop": r.get("crop", ""),
        })
    return buf.getvalue()


def parse_review(text):
    """Read a figure-review CSV into per-page figure records with the reviewer's edits.

    decorative accepts y/yes/true/1; reject/skip in flag drops the figure.

    :param str text: CSV text.
    :returns: {page: [records]}
    :rtype: dict
    """
    out = {}
    for row in csv.DictReader(io.StringIO(text.lstrip("﻿"))):
        try:
            page = int(row.get("page") or 0)
            n = int(float(row.get("n") or 1))
            bbox = [float(v) for v in re.split(r"[\s,]+", (row.get("bbox") or "").strip())]
        except ValueError:
            continue
        if len(bbox) != 4:
            continue
        out.setdefault(page, []).append({
            "n": n, "bbox": bbox, "kind": row.get("kind", ""),
            "caption": row.get("caption", ""),
            "decorative": (row.get("decorative") or "").strip().lower() in ("y", "yes", "true", "1"),
            "alt": (row.get("alt") or "").strip(),
            "long_description": (row.get("long_description") or "").strip() or None,
            "flag": (row.get("flag") or "").strip(), "notes": row.get("notes", ""),
            "crop": row.get("crop", ""),
        })
    return out


def _page_number(page):
    return page["page_no"] or 1


def page_dir(page):
    """Output path parts for a page's figures, under the item.

    :param dict page: A prep.stage_pages() entry.
    :rtype: tuple
    """
    if page["kind"] == "pdf":
        return ("accessibility", page["filename"], str(page["page_no"]))
    return ("accessibility", page["filename"])


def review_path(item, filename):
    """CaskFS path of a source file's figure-review.csv.

    :rtype: str
    """
    return items.dest_dir(item, f"accessibility/{filename}") + "/figure-review.csv"


def read_review(item, filename):
    """A source file's reviewed figures, or {} when there's no review CSV yet.

    :rtype: dict
    """
    try:
        return parse_review(fs.read(review_path(item, filename)).decode("utf-8"))
    except FileNotFoundError:
        return {}


def append_review(item, filename, source_path, rows):
    """Append newly detected figures to a source file's review CSV.

    :param ItemLocation item: Resolved item location.
    :param str filename: The source file.
    :param str source_path: Its CaskFS path, for lineage.
    :param list[dict] rows: Records plus 'page'.
    :returns: The CSV path, or None when there was nothing to add.
    :rtype: str|None
    """
    if not rows:
        return None
    path = review_path(item, filename)
    try:
        existing = fs.read(path).decode("utf-8")
    except FileNotFoundError:
        existing = ""
    text = existing + review_rows_text(rows, header=not existing)
    return derivative.write(
        type=item.dest_type, collection=item.collection,
        rel_path=items.dest_rel(item, "accessibility", filename, "figure-review.csv"),
        data=text.encode("utf-8"), source_files=[source_path],
        opts={**items.dest_opts(item), "replace": True, "link_relation": REVIEW_LINK_RELATION},
    )["path"]


def page_figures(item, page, image, opts={}):
    """Detected and described figures for one page: reviewed, cached, or new.

    Reviewer rows win, then a cached figures.json; otherwise one detect call
    plus one describe call per informative figure, published with crops.

    :param ItemLocation item: Resolved item location.
    :param dict page: A prep.stage_pages() entry.
    :param str|callable image: Local page image to detect on and crop from, or
        a callable returning it — only called when the page isn't reviewed or
        cached, so callers needn't render the image for cached pages.
    :param dict opts: 'review' ({page: records} from read_review()),
        'page_alt' (str — reuse for the largest figure instead of generating),
        'comic' (bool — a page with no informative figure, or an unusable
        detection, is described as one whole-page figure: a comic page's art
        always carries meaning), plus describe() opts.
    :returns: (records, fresh) — fresh is True when just detected.
    :rtype: tuple[list[dict], bool]
    """
    page_no = _page_number(page)
    review = opts.get("review") or {}
    if page_no in review:
        return review[page_no], False
    parts = page_dir(page)
    cache_path = items.dest_dir(item, "/".join(parts)) + "/figures.json"
    try:
        return json.loads(fs.read(cache_path)), False
    except FileNotFoundError:
        pass

    if callable(image):
        image = image()
    found = detect(image, opts)
    if opts.get("comic") and not any(not f["decorative"] for f in (found or [])):
        found = [{"bbox": list(WHOLE_PAGE), "kind": "drawing", "caption": "", "decorative": False}]
    if found is None:
        utils.warn(f"{page['filename']} page {page_no}: figure detection output unusable; "
                   "left without figures (not cached)")
        return [], False
    informative = [i for i, f in enumerate(found) if not f["decorative"]]
    curated = None
    if opts.get("page_alt") and informative:
        curated = max(informative, key=lambda i: (found[i]["bbox"][2] - found[i]["bbox"][0])
                      * (found[i]["bbox"][3] - found[i]["bbox"][1]))
    write_opts = {**items.dest_opts(item), "replace": True}
    blocks = page_text_blocks(page) if informative else []
    figs = []
    for n, f in enumerate(found, 1):
        rec = dict(f, n=n, alt="", long_description=None, flags=[], crop="")
        cropped = source_crop(page, image, f["bbox"])
        crop_name = f"figure-{n}.jpg"
        derivative.write(
            type=item.dest_type, collection=item.collection,
            rel_path=items.dest_rel(item, *parts, crop_name), data=cropped.data,
            source_files=[page["source_path"]],
            opts={**write_opts, "link_relation": FIGURE_CROP_LINK_RELATION},
        )
        rec["crop"] = "/".join((*parts[1:], crop_name))
        if not f["decorative"]:
            if curated == n - 1:
                rec["alt"] = opts["page_alt"]
            else:
                total = page["count"] or 1
                caption = "" if opts.get("comic") else f["caption"]
                alt, long_desc, flags = describe(cropped, f["kind"], caption,
                                                 {**opts, "page": (page_no, total),
                                                  "label": f.get("label", ""),
                                                  "nearby": nearby_text(blocks, f)})
                rec.update(alt=alt, long_description=long_desc, flags=flags)
        figs.append(rec)
    derivative.write(
        type=item.dest_type, collection=item.collection,
        rel_path=items.dest_rel(item, *parts, "figures.json"),
        data=json.dumps(figs, ensure_ascii=False, indent=1).encode("utf-8"),
        source_files=[page["source_path"]],
        opts={**write_opts, "link_relation": FIGURES_LINK_RELATION},
    )
    return figs, True
