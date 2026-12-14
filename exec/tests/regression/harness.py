"""
Regression harness for PDF remediation.

A case is a folder holding a real (or built) document, the model replies a
run recorded for it, and the numbers that run produced:

    <case>/
      case.json      title, tag options, 'expected' numbers, 'order' (lists of
                     phrases that must be read in that order), optional 'live' checks
      source.pdf     what the tagger reads (fonts already embedded)
      original.pdf   optional: the file as it arrived, for the existing-tags check
      pages/<n>/     layout.json, figures.json, alt-text.json — any may be missing

replay() tags source.pdf from the recorded replies, so it needs no network
and gives the same answer every time; measure() turns the result into
numbers; compare() checks them against case.json. A change to the tagging
code that moves a number fails the test until someone looks and re-records
(see README.md).

What replay does not cover: the model's replies themselves. live() calls
Samwise again for a few pages and checks the descriptions against loose
rules; it only runs when asked.

Cases live in tests/regression/cases (committed) and, when
DIGTK_REGRESSION_CORPUS is set, in that folder too: documents that cannot
be committed to a public repository.
"""
import hashlib
import json
import os
import shutil
import tempfile

import pikepdf
import pymupdf

from digtk.models import alt_utils, existing_tags, figures, pdf_inplace, pdf_tag

HERE = os.path.dirname(os.path.abspath(__file__))
CASES_DIR = os.path.join(HERE, "cases")
CORPUS_ENV = "DIGTK_REGRESSION_CORPUS"
LIVE_ENV = "DIGTK_REGRESSION_LIVE"
# tag options a case records; everything else keeps the tagger's default
TAG_OPTS = ("lang", "strict", "lookahead", "paragraphs")
DEFAULT_OPTS = {"lang": "en-US", "paragraphs": True}
_LIVE_PAGE_PX = 1600
_PAGE_FILES = ("layout.json", "figures.json", "alt-text.json")


def case_dirs():
    """Every case folder: the committed ones, then the local corpus.

    :rtype: list[str]
    """
    roots = [CASES_DIR]
    if os.environ.get(CORPUS_ENV):
        roots.append(os.environ[CORPUS_ENV])
    found = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            if os.path.isfile(os.path.join(root, name, "case.json")):
                found.append(os.path.join(root, name))
    return found


def load(case_dir):
    """Read a case.

    :param str case_dir: Case folder.
    :returns: case.json's content plus 'dir', 'name', 'source' and
        'original' (path or None).
    :rtype: dict
    """
    with open(os.path.join(case_dir, "case.json"), encoding="utf-8") as f:
        case = json.load(f)
    original = os.path.join(case_dir, "original.pdf")
    return {**case, "dir": case_dir, "name": os.path.basename(case_dir),
            "source": os.path.join(case_dir, "source.pdf"),
            "original": original if os.path.isfile(original) else None}


def _page_json(case_dir, page_no, name):
    """A recorded reply for one page, or None.

    :rtype: dict|list|None
    """
    try:
        with open(os.path.join(case_dir, "pages", str(page_no), name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def recorded(case):
    """The recorded replies of a case, shaped as the tagger takes them.

    :param dict case: load() result.
    :returns: {'alt': [str|None], 'layouts': [dict|None], 'figures': [[spec]]}
    :rtype: dict
    """
    with pymupdf.open(case["source"]) as doc:
        count = len(doc)
    alt, layouts, specs = [], [], []
    for n in range(1, count + 1):
        alt.append((_page_json(case["dir"], n, "alt-text.json") or {}).get("alt") or None)
        layouts.append(_page_json(case["dir"], n, "layout.json"))
        specs.append(figures.for_tagger(_page_json(case["dir"], n, "figures.json") or []))
    return {"alt": alt, "layouts": layouts, "figures": specs}


def replay(case, dest):
    """Tag a case's source from its recorded replies.

    :param dict case: load() result.
    :param str dest: Where to write the tagged PDF.
    :returns: pdf_inplace.tag_pdf_inplace() stats.
    :rtype: dict
    """
    opts = {**DEFAULT_OPTS, **{k: v for k, v in (case.get("opts") or {}).items() if k in TAG_OPTS}}
    return pdf_inplace.tag_pdf_inplace(case["source"], dest, case.get("title") or case["name"],
                                       {**opts, **recorded(case)})


def tagged_text(tagged):
    """The document's text in the order its tags give it: what a screen
    reader would read, page by page.

    :param str tagged: Tagged PDF.
    :returns: One string per run of text, in tag order.
    :rtype: list[str]
    """
    out = []

    def visit(block):
        for line in block.get("lines") or []:
            text = " ".join("".join(span["text"] for span in line["spans"]).split())
            if text:
                out.append(text)
        for inner in block.get("blocks") or []:
            visit(inner)

    with pymupdf.open(tagged) as doc:
        for page in doc:
            textpage = page.get_textpage(flags=pymupdf.TEXT_COLLECT_STRUCTURE)
            for block in json.loads(textpage.extractJSON())["blocks"]:
                visit(block)
    return out


def out_of_order(text, phrases):
    """The first phrase that is missing or comes before the one listed ahead of it.

    :param list[str] text: tagged_text() result.
    :param list[str] phrases: Phrases in the order they must be read.
    :returns: A line describing the fault, or None when the order holds.
    :rtype: str|None
    """
    joined = " ".join(text)
    at = 0
    for phrase in phrases:
        found = joined.find(phrase, at)
        if found < 0:
            where = "missing" if phrase not in joined else "read too early"
            return f"reading order: {phrase!r} is {where}"
        at = found + len(phrase)
    return None


def measure(tagged, stats, opts={}):
    """The numbers a tagged PDF is judged by.

    :param str tagged: Tagged PDF.
    :param dict stats: The tagger's stats for it.
    :param dict opts: 'verapdf' (binary name or path; default 'verapdf').
        Compliance is only measured when it is installed.
    :returns: Counts per kind of tag, the tagger's own counts, 'structure'
        (a digest of the sequence of tags), 'reading_order' (a digest of the
        text in tag order, so any reordering shows up), and with veraPDF
        'compliant' and 'failed_rules'.
    :rtype: dict
    """
    with pikepdf.open(tagged) as pdf:
        elems = existing_tags.walk_tree(pdf)
        roles = [role for _, role, _ in elems]
        with_alt = sum(1 for e, role, _ in elems if role == "Figure" and existing_tags._has_alt(e))

    def count(*names):
        return sum(1 for r in roles if r in names)

    metrics = {
        "pages": stats["pages"],
        "figures": count("Figure"), "figures_with_alt": with_alt,
        "tables": count("Table"), "table_rows": count("TR"), "table_headers": count("TH"),
        "headings": sum(1 for r in roles if r.startswith("H")),
        "lists": count("L"), "list_items": count("LI"),
        "paragraphs": count("P"), "captions": count("Caption"),
        "bookmarks": stats.get("bookmarks", 0),
        "untagged_images": stats.get("untagged_images", 0),
        "unmatched_spans": stats.get("unmatched_spans", 0),
        "words": stats.get("words", 0),
        "structure": hashlib.sha1(",".join(roles).encode()).hexdigest()[:12],
        "reading_order": hashlib.sha1("\n".join(tagged_text(tagged)).encode()).hexdigest()[:12],
    }
    binary = opts.get("verapdf", "verapdf")
    if shutil.which(binary):
        ua = pdf_tag.validate_ua(tagged, opts={"verapdf": binary})
        metrics.update(compliant=ua["compliant"], failed_rules=ua["failed_rules"])
    return metrics


def measure_existing(original):
    """What the existing-tags check says about a file as it arrived.

    :param str original: The PDF as received.
    :returns: {'tagged', 'usable', 'problems' (sorted codes), 'figures',
        'figures_without_alt', 'unmarked'}
    :rtype: dict
    """
    report = existing_tags.inspect(original)
    return {"tagged": report["tagged"], "usable": report["usable"],
            "problems": sorted({p["code"] for p in report["problems"]}),
            "figures": report["figures"], "figures_without_alt": report["figures_without_alt"],
            "unmarked": report["unmarked"]}


def compare(metrics, expected):
    """Check measured numbers against the expected ones.

    :param dict metrics: measure() or measure_existing() result.
    :param dict expected: {name: value} for an exact match, or
        {name: {'min': a, 'max': b}} for a range (either bound optional).
        A name missing from metrics is skipped: veraPDF may not be installed.
    :returns: One line per mismatch; [] when everything matches.
    :rtype: list[str]
    """
    problems = []
    for name, want in expected.items():
        if name not in metrics:
            continue
        got = metrics[name]
        if isinstance(want, dict):
            if "min" in want and got < want["min"]:
                problems.append(f"{name}: {got}, expected at least {want['min']}")
            if "max" in want and got > want["max"]:
                problems.append(f"{name}: {got}, expected at most {want['max']}")
        elif got != want:
            problems.append(f"{name}: {got}, expected {want}")
    return problems


def run(case):
    """Replay a case and compare it with its expected numbers.

    :param dict case: load() result.
    :returns: {'metrics', 'existing' (or None), 'problems' ([str])}
    :rtype: dict
    """
    with tempfile.TemporaryDirectory() as tmp:
        tagged = os.path.join(tmp, "tagged.pdf")
        metrics = measure(tagged, replay(case, tagged))
        orders = [out_of_order(tagged_text(tagged), phrases) for phrases in case.get("order") or []]
    problems = compare(metrics, case.get("expected") or {}) + [o for o in orders if o]
    existing = None
    if case["original"]:
        existing = measure_existing(case["original"])
        problems += [f"existing tags, {p}" for p in compare(existing, case.get("expected_existing") or {})]
    return {"metrics": metrics, "existing": existing, "problems": problems}


def record(name, source, replies, opts={}):
    """Make or refresh a case from a finished run.

    :param str name: Case name (its folder).
    :param str source: The PDF the tagger read: the run's searchable.pdf,
        which has its fonts embedded.
    :param str replies: The run's accessibility/<file>/ export folder, with
        one numbered folder per page.
    :param dict opts: 'root' (where cases go; default the local corpus, else
        the committed cases), 'original' (the PDF as received), 'title',
        'tag_opts' (dict of TAG_OPTS), 'order' (lists of phrases, see
        out_of_order()), 'live' (dict, see live()).
    :returns: The case folder.
    :rtype: str
    """
    root = opts.get("root") or os.environ.get(CORPUS_ENV) or CASES_DIR
    case_dir = os.path.join(root, name)
    os.makedirs(case_dir, exist_ok=True)
    if os.path.abspath(source) != os.path.abspath(os.path.join(case_dir, "source.pdf")):
        shutil.copyfile(source, os.path.join(case_dir, "source.pdf"))
    if opts.get("original"):
        shutil.copyfile(opts["original"], os.path.join(case_dir, "original.pdf"))
    if replies:
        for entry in sorted(os.listdir(replies)):
            page_dir = os.path.join(replies, entry)
            if not (entry.isdigit() and os.path.isdir(page_dir)):
                continue
            for filename in _PAGE_FILES:
                src = os.path.join(page_dir, filename)
                if os.path.isfile(src):
                    os.makedirs(os.path.join(case_dir, "pages", entry), exist_ok=True)
                    shutil.copyfile(src, os.path.join(case_dir, "pages", entry, filename))
    case = {"title": opts.get("title") or name, "opts": opts.get("tag_opts") or {}}
    for key in ("order", "live"):
        if opts.get(key):
            case[key] = opts[key]
    _write_case(case_dir, case)
    return update(case_dir)


def update(case_dir):
    """Re-measure a case and store the numbers as its new expected values.

    Hand-set ranges ({'min': ...}) are kept as they are.

    :param str case_dir: Case folder.
    :returns: The case folder.
    :rtype: str
    """
    case = load(case_dir)
    result = run({**case, "expected": {}, "expected_existing": {}})
    stored = {k: v for k, v in case.items() if k not in ("dir", "name", "source", "original")}
    for key, measured in (("expected", result["metrics"]), ("expected_existing", result["existing"])):
        if measured is None:
            stored.pop(key, None)
            continue
        ranges = {k: v for k, v in (case.get(key) or {}).items() if isinstance(v, dict)}
        stored[key] = {**measured, **ranges}
    _write_case(case_dir, stored)
    return case_dir


def _write_case(case_dir, case):
    with open(os.path.join(case_dir, "case.json"), "w", encoding="utf-8") as f:
        json.dump(case, f, indent=2, ensure_ascii=False)
        f.write("\n")


def live(case):
    """Ask the model again about some pages and check what comes back.

    Descriptions change from run to run, so the checks are loose: enough
    figures found, every alt text within the style rules, no two figures on
    a page given the same words, and any word the case says a page's
    descriptions must mention.

    :param dict case: load() result with a 'live' block: {'pages': [page
        numbers], 'min_figures': int, 'mention': {page: [words — at least one
        figure on that page must contain each]}}.
    :returns: One line per problem; [] when the descriptions hold up.
    :rtype: list[str]
    """
    spec = case.get("live") or {}
    problems, total = [], 0
    with tempfile.TemporaryDirectory() as tmp, pymupdf.open(case["source"]) as doc:
        for page_no in spec.get("pages") or []:
            pg = doc[page_no - 1]
            zoom = _LIVE_PAGE_PX / max(pg.rect.width, pg.rect.height)
            image = os.path.join(tmp, f"page-{page_no}.jpg")
            pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).save(image)
            page = {"kind": "pdf", "pdf_path": case["source"], "page_no": page_no,
                    "count": len(doc), "filename": case["name"]}
            found = [f for f in (figures.detect(image) or []) if not f["decorative"]]
            blocks = figures.page_text_blocks(page)
            alts = []
            for f in found:
                alt, _long, _flags = figures.describe(
                    figures.source_crop(page, image, f["bbox"]), f["kind"], f["caption"],
                    {"title": case.get("title"), "page": (page_no, len(doc)),
                     "label": f.get("label", ""), "nearby": figures.nearby_text(blocks, f)})
                alts.append(alt)
                for flag in alt_utils.validate_alt(alt):
                    problems.append(f"page {page_no}: {flag}: {alt!r}")
            total += len(alts)
            repeats = {a for a in alts if a and alts.count(a) > 1}
            for alt in sorted(repeats):
                problems.append(f"page {page_no}: {alts.count(alt)} figures share one description: {alt!r}")
            for word in (spec.get("mention") or {}).get(str(page_no), []):
                if not any(word.lower() in a.lower() for a in alts):
                    problems.append(f"page {page_no}: no description mentions {word!r}")
    if total < spec.get("min_figures", 0):
        problems.append(f"{total} figure(s) described, expected at least {spec['min_figures']}")
    return problems
