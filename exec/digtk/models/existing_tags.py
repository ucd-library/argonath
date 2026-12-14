"""
A PDF's own tags: are they worth keeping, and if so, finish them.

Many PDFs arrive tagged already: exported from Word or InDesign, printed
from a browser, or remediated before. pdf_inplace.tag_pdf_inplace() drops
whatever tree is there and builds its own from how the page looks, which is
a loss when the existing tree came from the document's real structure.

inspect() reads the existing tree and the page content and reports what is
there and what is wrong with it. Problems split in two:

- blocking (report['problems']): faults that mean the tree cannot be trusted
  or cannot pass PDF/UA-1 without restructuring it: content that is neither
  tagged nor an artifact, list / table elements nested wrongly, heading
  levels that do not start at H1 or that skip, roles with no standard
  mapping, a long document with no headings. Any of these and the caller
  should rebuild the tags.
- fixable (report['fixable']): things complete() adds without touching the
  structure: figures with no alt text, missing language, title, PDF/UA
  marker, tab order.

complete() keeps the tree, gives each figure that lacks one an alt text
(from the figures step's boxes, else from a describe callback) and writes
the document-level entries. The caller then validates the result and falls
back to rebuilding if it still fails.

Known limits: bookmarks are not made in keep mode (heading text is not read
back out of the content); figure boxes come from the images and paths drawn
inside the figure's marked content, so a figure made only of text has none
and is left without alt text.
"""
import hashlib

import pikepdf
from pikepdf import Dictionary, Name

from digtk.models import pdf_inplace, pdf_tag

# PDF 1.7 (ISO 32000-1, 14.8.4) standard structure types.
STANDARD_ROLES = frozenset({
    "Document", "Part", "Art", "Sect", "Div", "BlockQuote", "Caption", "TOC", "TOCI",
    "Index", "NonStruct", "Private", "P", "H", "H1", "H2", "H3", "H4", "H5", "H6",
    "L", "LI", "Lbl", "LBody", "Table", "TR", "TH", "TD", "THead", "TBody", "TFoot",
    "Span", "Quote", "Note", "Reference", "BibEntry", "Code", "Link", "Annot",
    "Ruby", "RB", "RT", "RP", "Warichu", "WT", "WP", "Figure", "Formula", "Form",
})
HEADINGS_MIN_PAGES = 4   # a document this long with no headings is not navigable
_MAX_DEPTH = 200         # structure tree nesting guard
_MAX_FORM_DEPTH = 4
_MATCH_MIN_OVERLAP = 0.3  # share of the smaller box a figure and a spec must share
_PAINT_OPS = pdf_inplace._PATH_PAINT | pdf_inplace._TEXT_SHOW | {"sh", "INLINE IMAGE"}
_CHILDREN = {
    "L": {"L", "LI", "Caption"},
    "LI": {"Lbl", "LBody"},
    "Table": {"TR", "THead", "TBody", "TFoot", "Caption"},
    "THead": {"TR"}, "TBody": {"TR"}, "TFoot": {"TR"},
    "TR": {"TH", "TD"},
}
# Grouping elements a strict parent's kids may sit inside.
_TRANSPARENT = {"NonStruct", "Div", "Span"}


def _role(elem, role_map):
    """An element's standard role: its /S followed through the RoleMap.

    :param elem: Structure element dictionary.
    :param role_map: The tree's /RoleMap, or None.
    :returns: Role without the leading slash; a non-standard one when unmapped.
    :rtype: str
    """
    name = str(elem.get("/S", ""))
    for _ in range(8):  # a RoleMap may chain; never loop on a cycle
        if name[1:] in STANDARD_ROLES or role_map is None or name not in role_map:
            break
        name = str(role_map[name])
    return name[1:]


def _kids(elem):
    """An element's /K as a list.

    :rtype: list
    """
    k = elem.get("/K")
    if k is None:
        return []
    return list(k) if isinstance(k, pikepdf.Array) else [k]


def _is_elem(kid):
    """Whether a /K entry is a structure element (not an MCID, MCR or OBJR).

    :rtype: bool
    """
    return isinstance(kid, Dictionary) and "/S" in kid and str(kid.get("/Type", "/StructElem")) == "/StructElem"


def walk_tree(pdf):
    """Every structure element of a PDF, in reading order.

    :param pikepdf.Pdf pdf: Open PDF.
    :returns: [(element, role, parent role or None)]; [] when untagged.
    :rtype: list[tuple]
    """
    root = pdf.Root.get("/StructTreeRoot")
    if root is None:
        return []
    role_map = root.get("/RoleMap")
    out, seen = [], set()

    def visit(elem, parent, depth):
        if depth > _MAX_DEPTH:
            return
        if elem.is_indirect:
            if elem.objgen in seen:
                return
            seen.add(elem.objgen)
        role = _role(elem, role_map)
        out.append((elem, role, parent))
        for kid in _kids(elem):
            if _is_elem(kid):
                visit(kid, role, depth + 1)

    for kid in _kids(root):
        if _is_elem(kid):
            visit(kid, None, 0)
    return out


def _props(operands, op, resources):
    """A BDC's property dictionary, resolving a /Properties name.

    :rtype: pikepdf.Dictionary|None
    """
    if op != "BDC" or len(operands) < 2:
        return None
    props = operands[1]
    if isinstance(props, Name) and resources is not None:
        props = (resources.get("/Properties") or Dictionary()).get(str(props))
    return props if isinstance(props, Dictionary) else None


def page_marks(page, depth=0, resources=None, ops=None, ctm=pdf_inplace._IDENT):
    """What a page's content stream marks, and what it leaves unmarked.

    :param page: pikepdf page (or, on recursion, a form XObject).
    :param int depth: Form nesting, internal.
    :returns: {'boxes': {mcid: [x0, y0, x1, y1] in page points, from images,
        forms and paths}, 'images': {mcid: [sha1 of each image drawn]},
        'unmarked': painting operators that are neither inside an MCID nor
        inside an /Artifact, 'painted': all painting operators}. An
        unparseable page counts as nothing.
    :rtype: dict
    """
    marks = {"boxes": {}, "images": {}, "unmarked": 0, "painted": 0}
    if ops is None:
        try:
            ops = list(pikepdf.parse_content_stream(page))
        except Exception:  # noqa: BLE001 — an unreadable page has nothing to report
            return marks
        resources = page.obj.get("/Resources") if hasattr(page, "obj") else page.get("/Resources")
    stack, mc = [], []  # graphics state; marked content: 'artifact', an MCID, or None
    pts = []

    def owner():
        for m in reversed(mc):
            if m is not None:
                return m
        return None

    def grow(mcid, box):
        if not isinstance(mcid, int):
            return
        old = marks["boxes"].get(mcid)
        marks["boxes"][mcid] = box if old is None else [
            min(old[0], box[0]), min(old[1], box[1]), max(old[2], box[2]), max(old[3], box[3])]

    def painted(box=None):
        marks["painted"] += 1
        who = owner()
        if who is None:
            marks["unmarked"] += 1
        elif box is not None:
            grow(who, box)

    for operands, op in ops:
        o = str(op)
        if o == "q":
            stack.append(ctm)
        elif o == "Q":
            ctm = stack.pop() if stack else ctm
        elif o == "cm" and len(operands) == 6:
            ctm = pdf_inplace._mul(tuple(pdf_inplace._floats(operands)), ctm)
        elif o in ("BDC", "BMC"):
            props = _props(operands, o, resources)
            if operands and str(operands[0]) == "/Artifact":
                mc.append("artifact")
            elif props is not None and "/MCID" in props:
                mc.append(int(props["/MCID"]))
            else:
                mc.append(None)
        elif o == "EMC":
            if mc:
                mc.pop()
        elif o in pdf_inplace._PATH_CONSTRUCT:
            v = pdf_inplace._floats(operands)
            if o == "re" and len(v) == 4:
                pts += [pdf_inplace._apply(ctm, v[0], v[1]), pdf_inplace._apply(ctm, v[0] + v[2], v[1] + v[3])]
            elif o != "h":
                pts += [pdf_inplace._apply(ctm, v[k], v[k + 1]) for k in range(0, len(v) - 1, 2)]
        elif o == "n":
            pts = []
        elif o in pdf_inplace._PATH_PAINT:
            box = None
            if pts:
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                box = [min(xs), min(ys), max(xs), max(ys)]
            painted(box)
            pts = []
        elif o in pdf_inplace._TEXT_SHOW or o == "sh":
            painted()
        elif o == "INLINE IMAGE":
            painted(pdf_inplace._unit_box(ctm))
        elif o == "Do" and operands:
            xobjs = resources.get("/XObject") if resources is not None else None
            xo = xobjs.get(str(operands[0])) if xobjs is not None else None
            sub = str(xo.get("/Subtype")) if xo is not None else ""
            if sub == "/Image":
                painted(pdf_inplace._unit_box(ctm))
                who = owner()
                if isinstance(who, int):
                    try:
                        digest = hashlib.sha1(xo.read_raw_bytes()).hexdigest()
                    except Exception:  # noqa: BLE001 — an unreadable image just has no digest
                        digest = None
                    marks["images"].setdefault(who, []).append(digest)
            elif sub == "/Form":
                who = owner()
                if who is not None or depth >= _MAX_FORM_DEPTH:
                    # owned as a whole by the enclosing mark
                    painted(_form_box(xo, ctm))
                    continue
                # an unmarked form: what counts is how its own content is marked
                try:
                    inner_ops = list(pikepdf.parse_content_stream(xo))
                except Exception:  # noqa: BLE001
                    continue
                m = xo.get("/Matrix")
                inner_ctm = pdf_inplace._mul(tuple(pdf_inplace._floats(m)), ctm) if m is not None else ctm
                inner = page_marks(xo, depth + 1, xo.get("/Resources") or resources, inner_ops, inner_ctm)
                marks["painted"] += inner["painted"]
                marks["unmarked"] += inner["unmarked"]
                # MCIDs inside a form are numbered for the form, not the page: no boxes kept
    return marks


def _form_box(xo, ctm):
    """Page-space box of a form XObject's /BBox under its /Matrix and the CTM.

    :rtype: list[float]|None
    """
    bbox = xo.get("/BBox")
    if bbox is None:
        return None
    x0, y0, x1, y1 = pdf_inplace._floats(bbox)
    m = xo.get("/Matrix")
    full = pdf_inplace._mul(tuple(pdf_inplace._floats(m)), ctm) if m is not None else ctm
    cs = [pdf_inplace._apply(full, x, y) for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1))]
    return [min(c[0] for c in cs), min(c[1] for c in cs), max(c[0] for c in cs), max(c[1] for c in cs)]


def _has_alt(elem):
    """Whether a figure already carries a text alternative.

    :rtype: bool
    """
    return any(str(elem.get(key, "")).strip() for key in ("/Alt", "/ActualText"))


def inspect(path):
    """Report on a PDF's existing tags and whether they are worth keeping.

    :param str path: PDF to read.
    :returns: {'tagged' (bool — has a structure tree with elements),
        'usable' (bool — tagged and no blocking problem), 'pages',
        'counts' ({standard role: n}), 'figures', 'figures_without_alt',
        'unmarked' (painting operators neither tagged nor artifacts),
        'problems' ([{'code', 'count', 'detail'}] — blocking),
        'fixable' ([str] — what complete() would add)}
    :rtype: dict
    """
    with pikepdf.open(path) as pdf:
        return _inspect(pdf)


def _inspect(pdf):
    """inspect() on an open PDF.

    :rtype: dict
    """
    root = pdf.Root
    pages = len(pdf.pages)
    elems = walk_tree(pdf)
    counts = {}
    for _, role, _ in elems:
        counts[role] = counts.get(role, 0) + 1
    report = {"tagged": bool(elems), "usable": False, "pages": pages, "counts": counts,
              "figures": counts.get("Figure", 0), "figures_without_alt": 0, "unmarked": 0,
              "problems": [], "fixable": []}
    if not elems:
        report["problems"].append({"code": "NOT_TAGGED", "count": 1, "detail": "no structure tree"})
        return report

    problems = _structure_problems(elems, root.StructTreeRoot.get("/RoleMap"), pages)

    unmarked = unmarked_pages = 0
    for page in pdf.pages:
        marks = page_marks(page)
        if marks["unmarked"]:
            unmarked += marks["unmarked"]
            unmarked_pages += 1
    report["unmarked"] = unmarked
    if unmarked:
        problems.insert(0, {"code": "UNMARKED_CONTENT", "count": unmarked,
                            "detail": f"{unmarked} drawing operation(s) on {unmarked_pages} page(s) are "
                                      "neither tagged nor marked as artifacts"})
    report["problems"] = problems

    report["figures_without_alt"] = sum(1 for elem, role, _ in elems if role == "Figure" and not _has_alt(elem))
    if report["figures_without_alt"]:
        report["fixable"].append("FIGURE_ALT")
    if not str(root.get("/Lang", "")).strip():
        report["fixable"].append("LANGUAGE")
    if not (pdf.docinfo is not None and str(pdf.docinfo.get("/Title", "")).strip()):
        report["fixable"].append("TITLE")
    mark_info = root.get("/MarkInfo")
    if mark_info is None or not bool(mark_info.get("/Marked", False)):
        report["fixable"].append("MARKED")
    report["usable"] = not problems
    return report


def _structure_problems(elems, role_map, pages):
    """Blocking faults in the tree itself: unmapped roles, wrong nesting in
    lists and tables, heading levels, and a long document with no headings.

    :param list[tuple] elems: walk_tree() result.
    :param role_map: The tree's /RoleMap, or None.
    :param int pages: Page count.
    :returns: [{'code', 'count', 'detail'}]
    :rtype: list[dict]
    """
    def kid_role(kid):
        return _role(kid, role_map)

    problems = []
    unknown = sorted({role for _, role, _ in elems if role not in STANDARD_ROLES})
    if unknown:
        problems.append({"code": "UNKNOWN_ROLES", "count": len(unknown),
                         "detail": "roles with no standard mapping: " + ", ".join(unknown[:8])})
    nesting = {}
    for elem, role, _ in elems:
        allowed = _CHILDREN.get(role)
        if not allowed:
            continue
        for kid in _kids(elem):
            if not _is_elem(kid) or (kid_role(kid) not in allowed and kid_role(kid) not in _TRANSPARENT):
                nesting[role] = nesting.get(role, 0) + 1
    for role, count in sorted(nesting.items()):
        code = "TABLE_STRUCTURE" if role in ("Table", "THead", "TBody", "TFoot", "TR") else "LIST_STRUCTURE"
        problems.append({"code": code, "count": count,
                         "detail": f"{count} child(ren) of {role} are not "
                                   f"{' or '.join(sorted(_CHILDREN[role]))}"})
    levels = [int(role[1]) for _, role, _ in elems if len(role) == 2 and role[0] == "H" and role[1].isdigit()]
    if levels:
        if levels[0] != 1:
            problems.append({"code": "HEADING_ORDER", "count": 1,
                             "detail": f"the first heading is H{levels[0]}, not H1"})
        skips = sum(1 for a, b in zip(levels, levels[1:]) if b > a + 1)
        if skips:
            problems.append({"code": "HEADING_ORDER", "count": skips,
                             "detail": f"{skips} heading(s) skip a level"})
    elif not any(role == "H" for _, role, _ in elems) and pages >= HEADINGS_MIN_PAGES:
        problems.append({"code": "NO_HEADINGS", "count": 1,
                         "detail": f"{pages} pages and no heading tags"})
    return problems


def summary(report):
    """One line on an inspect() report, for logs.

    :rtype: str
    """
    if not report["tagged"]:
        return "no existing tags"
    counts = report["counts"]
    headings = sum(n for role, n in counts.items() if role.startswith("H"))
    have = (f"{report['figures']} figure(s) ({report['figures_without_alt']} without alt text), "
            f"{counts.get('Table', 0)} table(s), {headings} heading(s)")
    if report["usable"]:
        return f"existing tags are sound: {have}"
    return f"existing tags have problems ({have}): " + "; ".join(p["detail"] for p in report["problems"])


def _figure_content(elem, page_index, default_page=None, depth=0):
    """The marked content a figure owns: [(page index, MCID)].

    :param elem: Figure structure element.
    :param dict page_index: {page objgen: index}.
    :rtype: list[tuple]
    """
    if depth > _MAX_DEPTH:
        return []
    pg = elem.get("/Pg", default_page)
    out = []
    for kid in _kids(elem):
        if isinstance(kid, int):
            if pg is not None and pg.objgen in page_index:
                out.append((page_index[pg.objgen], int(kid)))
        elif _is_elem(kid):
            out += _figure_content(kid, page_index, pg, depth + 1)
        elif isinstance(kid, Dictionary) and str(kid.get("/Type", "")) == "/MCR" and "/Stm" not in kid:
            kpg = kid.get("/Pg", pg)
            if kpg is not None and kpg.objgen in page_index and "/MCID" in kid:
                out.append((page_index[kpg.objgen], int(kid["/MCID"])))
    return out


def _fraction_box(box, page_box, rotate):
    """A page-space box as fractions of the rendered page, top-left origin.

    The inverse of pdf_inplace._rotate_specs() plus the y flip.

    :param list[float] box: [x0, y0, x1, y1] in page points (PDF space).
    :param list[float] page_box: pdf_tag.page_box().
    :param int rotate: The page's /Rotate.
    :rtype: list[float]
    """
    w = max(1.0, page_box[2] - page_box[0])
    h = max(1.0, page_box[3] - page_box[1])
    # unrotated fractions, y down
    x0, x1 = (box[0] - page_box[0]) / w, (box[2] - page_box[0]) / w
    y0, y1 = 1 - (box[3] - page_box[1]) / h, 1 - (box[1] - page_box[1]) / h
    r = rotate % 360

    def rot(fx, fy):
        if r == 90:
            return 1 - fy, fx
        if r == 180:
            return 1 - fx, 1 - fy
        if r == 270:
            return fy, 1 - fx
        return fx, fy

    cs = [rot(x, y) for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1))]
    clamp = lambda v: min(1.0, max(0.0, v))  # noqa: E731
    return [clamp(min(c[0] for c in cs)), clamp(min(c[1] for c in cs)),
            clamp(max(c[0] for c in cs)), clamp(max(c[1] for c in cs))]


def _overlap(a, b):
    """Shared area of two boxes as a share of the smaller one.

    :rtype: float
    """
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return w * h / smaller if smaller > 0 else 0.0


def complete(src_path, dest_path, title, opts={}):
    """Keep a PDF's own tags and add what they lack.

    Each figure without a text alternative gets one: from the figure spec
    that overlaps it most, else from opts['describe']. Figures drawing the
    same image (a repeated icon) are described once. Then the document
    language, title, PDF/UA marker, tab order and display-title preference
    are written. The structure itself is not changed.

    :param str src_path: Tagged source PDF (inspect() found it usable).
    :param str dest_path: Output path.
    :param str title: Document title.
    :param dict opts: 'lang' (str, default 'en-US' — only set when the PDF
        has none), 'figures' (per-page lists of {'bbox' in fractions of the
        rendered page, 'alt'}, or None), 'describe' (callable(page_index,
        bbox) -> alt text or '' — asked for a figure no spec covers).
    :returns: {'pages', 'figures', 'tables', 'headings', 'lists',
        'paragraphs', 'existing_tags': 'kept', 'alt_added' (figures given alt
        text here), 'alt_from_figures' (of those, from specs),
        'figures_without_alt' (still none: no box, or nothing to say)}
    :rtype: dict
    """
    figures = opts.get("figures") or []
    describe = opts.get("describe")
    pdf = pikepdf.open(src_path)
    root = pdf.Root
    elems = walk_tree(pdf)
    counts = {}
    for _, role, _ in elems:
        counts[role] = counts.get(role, 0) + 1
    stats = {
        "pages": len(pdf.pages), "figures": counts.get("Figure", 0), "tables": counts.get("Table", 0),
        "headings": sum(n for role, n in counts.items() if role.startswith("H")),
        "lists": counts.get("L", 0), "paragraphs": counts.get("P", 0),
        "existing_tags": "kept", "alt_added": 0, "alt_from_figures": 0, "figures_without_alt": 0,
    }

    page_index = {page.obj.objgen: i for i, page in enumerate(pdf.pages)}
    marks = {}     # page index -> page_marks()
    described = {}  # image digest -> alt, so a repeated icon costs one call
    for elem, role, _ in elems:
        if role != "Figure" or _has_alt(elem):
            continue
        box, page_no, digests = None, None, []
        for index, mcid in _figure_content(elem, page_index):
            if index not in marks:
                marks[index] = page_marks(pdf.pages[index])
            found = marks[index]["boxes"].get(mcid)
            if found is None or (page_no is not None and index != page_no):
                continue
            page_no = index
            box = found if box is None else [min(box[0], found[0]), min(box[1], found[1]),
                                             max(box[2], found[2]), max(box[3], found[3])]
            digests += marks[index]["images"].get(mcid, [])
        if box is None:
            stats["figures_without_alt"] += 1
            continue
        page = pdf.pages[page_no]
        frac = _fraction_box(box, pdf_tag.page_box(page.obj), int(page.obj.get("/Rotate", 0) or 0))
        alt, from_spec = "", False
        specs = figures[page_no] if page_no < len(figures) and figures[page_no] else []
        best = max(specs, key=lambda s: _overlap(frac, s["bbox"]), default=None)
        if best is not None and _overlap(frac, best["bbox"]) >= _MATCH_MIN_OVERLAP:
            alt, from_spec = (best.get("alt") or "").strip(), True
        key = digests[0] if len(digests) == 1 and digests[0] else None
        if not alt and key in described:
            alt = described[key]
        if not alt and describe is not None:
            alt = (describe(page_no, frac) or "").strip()
            if key:
                described[key] = alt
        if not alt:
            stats["figures_without_alt"] += 1
            continue
        elem.Alt = pikepdf.String(alt)
        stats["alt_added"] += 1
        stats["alt_from_figures"] += int(from_spec)

    for page in pdf.pages:
        page.obj.Tabs = Name.S
    mark_info = root.get("/MarkInfo")
    if mark_info is None:
        root.MarkInfo = Dictionary(Marked=True)
    else:
        mark_info.Marked = True
    if not str(root.get("/Lang", "")).strip():
        root.Lang = pikepdf.String(opts.get("lang", "en-US"))
    prefs = root.get("/ViewerPreferences")
    if prefs is None:
        root.ViewerPreferences = Dictionary(DisplayDocTitle=True)
    else:
        prefs.DisplayDocTitle = True
    if pdf.docinfo is None:
        pdf.docinfo = Dictionary()
    existing_title = str(pdf.docinfo.get("/Title", "")).strip()
    final_title = existing_title or title
    with pdf.open_metadata() as meta:
        meta["dc:title"] = final_title
        meta.register_xml_namespace("http://www.aiim.org/pdfua/ns/id/", "pdfuaid")
        meta["pdfuaid:part"] = "1"
    pdf.docinfo["/Title"] = pikepdf.String(final_title)
    pdf.save(dest_path)
    pdf.close()
    return stats
