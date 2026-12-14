"""
Remediate one PDF from anywhere in CaskFS into a tagged PDF anywhere else, in
phases that can run in separate processes — so a long PDF's pages can be
spread across parallel Dagster ops:

  init()    copy the PDF into a scratch workspace folder,
            /workspace/_scratch/[job id]/source/, and record the job (paths,
            steps, tool options, page count) in its remediation/manifest.json
  pages()   run every per-page step for a page range (alt text, OCR, ...,
            and tag-pdf's per-page work — accessibility.prepare_tag_pdf_pages()),
            caching each page's results in the scratch folder
  finish()  run tag-pdf, which finds the pages cached and only assembles, tags
            and validates; copy the tagged PDF to the destination with lineage
            back to the source; delete the scratch folder
  run()     all three in one process: init(), pages() over every page, finish()

A PDF that arrives with sound tags of its own (born-digital, already
tagged) is spotted at init() (accessibility.likely_keeps_existing_tags()):
tag-pdf keeps those tags and uses none of the per-page work, so pages() skips
it. If finish()'s tag-pdf rejects the tags after all (veraPDF still fails
with them kept), finish() does the page work then and tags again.

run() and the parallel route go through the same steps and the same cached
per-page functions, so a change to one is a change to both. Tool options are
fixed at init() and read back from the manifest by every later phase, so all
of a job's processes agree on them (and so on what their caches mean).

The scratch folder is a workspace folder whose username starts with "_" (see
digtk.models.workspace.SCRATCH_USER), so it never becomes a Dagster workspace
partition.
"""
import json
import os
import tempfile
import uuid

from digtk.lib import fs, items, pdf_render, utils
from digtk.models import accessibility, workspace

# Default steps: alt text first, so tag-pdf can use it.
REMEDIATE_STEPS = ["alt-text", "tag-pdf"]

# Steps a remediation can run (per-file steps only; tag-pdf is required).
ALLOWED_STEPS = [s for s in workspace.STEP_ORDER
                 if s not in workspace.FOLDER_STEPS and s != "tag-pdf-pages"]

# tag-pdf result fields finish() reports.
REMEDIATE_RESULT_FIELDS = ("compliant", "passed_rules", "failed_rules", "mode", "ocr_pages", "existing_tags",
                           "fonts_embedded", "fonts_not_embedded")

# Under the scratch folder: the job's manifest and the page phases' status files.
STATE_DIR = "remediation"
MANIFEST_NAME = "manifest.json"

# pages()' skip reason for a PDF whose own tags tag-pdf keeps.
KEPT_TAGS_SKIP = "existing tags are sound; tag-pdf keeps them"

# Worst first: how a step's status across page ranges combines.
_STATUS_RANK = ["error", "partial", "success", "skipped"]


def scratch_path(job_id):
    """
    :param str job_id: Job id.
    :returns: The job's scratch folder, 'cask:/workspace/_scratch/<job id>'.
    :rtype: str
    """
    return f"cask:{items.WORKSPACE_PREFIX}{workspace.SCRATCH_USER}/{job_id}"


def _state_path(job_id, name):
    """
    :param str job_id: Job id.
    :param str name: File name under the scratch folder's STATE_DIR.
    :rtype: str
    """
    return f"{scratch_path(job_id)}/{STATE_DIR}/{name}"


def read_manifest(job_id):
    """Read a job's manifest, as written by init().

    :param str job_id: Job id.
    :returns: The manifest.
    :rtype: dict
    :raises LookupError: If the job has no manifest (no init(), or already finished).
    """
    try:
        return json.loads(fs.read(_state_path(job_id, MANIFEST_NAME)))
    except FileNotFoundError:
        raise LookupError(f"no remediation job {job_id!r} (run init first; finish deletes it)")


def _check_paths(source, dest, steps):
    """Validate a remediation's paths and steps.

    :raises ValueError: On a non-cask:/ or non-PDF path, dest == source, or a
        step list without tag-pdf or with a step a remediation can't run.
    """
    if not (source.startswith("cask:/") and dest.startswith("cask:/")):
        raise ValueError(f"input and output must both be cask:/ paths, got {source!r} -> {dest!r}")
    if not source.lower().endswith(".pdf") or not dest.lower().endswith(".pdf"):
        raise ValueError(f"input and output must both be .pdf files, got {source!r} -> {dest!r}")
    if source.rstrip("/") == dest.rstrip("/"):
        raise ValueError("output must not be the input")
    if "tag-pdf" not in steps:
        raise ValueError(f"steps must include tag-pdf, got {steps}")
    unknown = [s for s in steps if s not in ALLOWED_STEPS]
    if unknown:
        raise ValueError(f"steps must be a subset of {ALLOWED_STEPS}, got {steps}")


def _cleanup(manifest, opts={}):
    """Delete a job's scratch folder, unless it's being kept for debugging.

    Never raises: a failed delete is only logged, so it can't mask a real error.

    :param dict manifest: The job's manifest.
    :param dict opts: 'keep_scratch' (bool) — keep it even if the manifest doesn't say so.
    """
    scratch = manifest["scratch"]
    if manifest.get("keep_scratch") or opts.get("keep_scratch"):
        utils.log(f"keeping scratch folder {scratch}")
        return
    try:
        fs.delete(scratch, {"directory": True})
    except Exception as e:  # noqa: BLE001 — don't mask the real error; scratch is just litter
        utils.warn(f"could not delete scratch folder {scratch}: {e}")


def init(source, dest, opts={}):
    """Start a remediation job: copy the PDF into a scratch folder and record the job.

    :param str source: 'cask:/...' PDF to remediate. Left untouched.
    :param str dest: 'cask:/...' path finish() writes the tagged PDF to (replaced if it exists).
    :param dict opts: 'steps' (list[str], default REMEDIATE_STEPS; must include
        tag-pdf; any of ALLOWED_STEPS), 'step_opts' (see workspace.run()),
        'job_id' (str, default 'reporting_job_id' or a random id — names the
        scratch folder), 'keep_scratch' (bool, default False — finish() leaves
        the scratch folder, for debugging), 'reporting_job_id' /
        'reporting_collection' (see workspace.run()).
    :returns: {"status": "success", "job_id": str, "scratch": str, "input": source,
        "output": dest, "filename": str, "pages": int (the PDF's page count),
        "keeps_existing_tags": bool (tag-pdf will likely keep the PDF's own
        tags, so pages() has nothing to do and need not be fanned out)}
    :rtype: dict
    :raises ValueError: On a bad source/dest or step list.
    """
    steps = opts.get("steps") or REMEDIATE_STEPS
    _check_paths(source, dest, steps)
    job_id = opts.get("job_id") or opts.get("reporting_job_id") or uuid.uuid4().hex[:12]
    name = os.path.basename(source)
    manifest = {
        "job_id": job_id, "scratch": scratch_path(job_id), "input": source, "output": dest,
        "filename": name, "steps": [s for s in ALLOWED_STEPS if s in steps],
        "step_opts": opts.get("step_opts") or {}, "keep_scratch": bool(opts.get("keep_scratch")),
        "reporting_job_id": opts.get("reporting_job_id"),
        "reporting_collection": opts.get("reporting_collection"),
    }
    staged = f"{manifest['scratch']}/{items.WORKSPACE_SOURCE_DIR}/{name}"
    try:
        utils.log(f"{name}: staging into {manifest['scratch']}")
        fs.copy(source, staged, {"replace": True})
        with tempfile.TemporaryDirectory() as tmp_dir:
            local = os.path.join(tmp_dir, name)
            fs.write(local, src=staged, opts={"replace": True})
            manifest["pages"] = pdf_render.page_count(local)
            manifest["keeps_existing_tags"] = accessibility.likely_keeps_existing_tags(
                local, manifest["step_opts"].get("tag-pdf", {}))
        fs.write(_state_path(job_id, MANIFEST_NAME), data=json.dumps(manifest, indent=2).encode(),
                 opts={"replace": True})
    except Exception:
        _cleanup(manifest)
        raise
    utils.log(f"{name}: {manifest['pages']} page(s), job {job_id}"
              + (f"; {KEPT_TAGS_SKIP}" if manifest["keeps_existing_tags"] else ""))
    return {"status": "success", "job_id": job_id, "scratch": manifest["scratch"], "input": source,
            "output": dest, "filename": name, "pages": manifest["pages"],
            "keeps_existing_tags": manifest["keeps_existing_tags"]}


def _page_steps(steps):
    """
    :param list[str] steps: A job's steps.
    :returns: The steps pages() runs: every per-page step, with tag-pdf's per-page part for tag-pdf.
    :rtype: list[str]
    """
    return ["tag-pdf-pages" if s == "tag-pdf" else s for s in steps]


def _summary(item_steps):
    """
    :param dict item_steps: One workspace.run() item's "steps".
    :returns: {step: "success"|"partial"|"skipped"|"error: ..."}
    :rtype: dict
    """
    summary = {}
    for step, step_result in item_steps.items():
        if "skipped" in step_result:
            summary[step] = "skipped"
        elif step_result.get("status") == "error":
            summary[step] = f"error: {step_result['error']}"
        else:
            summary[step] = step_result.get("status", "success")
    return summary


def pages(job_id, opts={}):
    """Run a job's per-page steps over a page range, caching each page's results.

    A page that fails is recorded (status "partial") and left for finish(),
    which redoes anything not cached. The step summary is also written to the
    scratch folder, for finish() to report. When init() found that tag-pdf
    will keep the PDF's own tags, nothing runs and every step is "skipped".

    :param str job_id: Job id (see init()).
    :param dict opts: 'pages' (set[int], optional — default every page),
        'force' (bool — run even when the tags are to be kept) and
        'step_opts' (dict, optional — replaces the manifest's; see finish()).
    :returns: {"status": "success"|"partial", "job_id", "pages": str (e.g.
        '1-5', or 'all'), "steps": {step: "success"|"partial"|"skipped"|"error: ..."},
        "skipped": KEPT_TAGS_SKIP (only when skipped)}
    :rtype: dict
    :raises LookupError: If there's no such job.
    :raises ValueError: If a page is past the end of the PDF.
    :raises RuntimeError: If every step failed (workspace.run()).
    """
    manifest = read_manifest(job_id)
    selected = set(opts.get("pages") or [])
    past_end = sorted(p for p in selected if p > manifest["pages"])
    if past_end:
        raise ValueError(f"page(s) {workspace.format_pages(past_end)} past the end of the "
                         f"{manifest['pages']}-page PDF")
    spec = workspace.format_pages(selected) if selected else "all"
    steps = _page_steps(manifest["steps"])
    status_path = _state_path(job_id, f"pages-{spec.replace(',', '_')}.json")
    if manifest.get("keeps_existing_tags") and not opts.get("force"):
        utils.log(f"{manifest['filename']}: {KEPT_TAGS_SKIP}; no page work for pages {spec}")
        status = {"status": "success", "job_id": job_id, "pages": spec,
                  "steps": {step: "skipped" for step in steps}, "skipped": KEPT_TAGS_SKIP}
        fs.write(status_path, data=json.dumps(status).encode(), opts={"replace": True})
        return status
    try:
        result = workspace.run(manifest["scratch"], {
            "steps": steps, "step_opts": opts.get("step_opts") or manifest["step_opts"],
            "files": [manifest["filename"]],
            "pages": selected, "reporting_job_id": manifest["reporting_job_id"],
            "reporting_collection": manifest["reporting_collection"],
        })
        status = {"status": result["status"], "job_id": job_id, "pages": spec,
                  "steps": _summary(result["items"][0]["steps"])}
    except RuntimeError as e:
        status = {"status": "error", "job_id": job_id, "pages": spec,
                  "steps": {step: f"error: {e}" for step in steps}}
        fs.write(status_path, data=json.dumps(status).encode(), opts={"replace": True})
        raise
    fs.write(status_path, data=json.dumps(status).encode(), opts={"replace": True})
    return status


def _rank(value):
    """
    :param str value: A _summary() value.
    :returns: Its index in _STATUS_RANK (lower is worse).
    :rtype: int
    """
    return _STATUS_RANK.index("error" if value.startswith("error") else value)


def _merge_page_statuses(job_id):
    """Combine every pages() status file of a job, worst status per step.

    :param str job_id: Job id.
    :returns: {step: summary value}
    :rtype: dict
    """
    merged = {}
    state_dir = f"{scratch_path(job_id)}/{STATE_DIR}"
    for entry in sorted(fs.ls(state_dir), key=lambda e: e.name):
        if entry.kind == "directory" or not entry.name.startswith("pages-"):
            continue
        status = json.loads(fs.read(f"{state_dir}/{entry.name}"))
        for step, value in status["steps"].items():
            if step not in merged or _rank(value) < _rank(merged[step]):
                merged[step] = value
    return merged


def _tag(manifest, step_opts):
    """Run tag-pdf on a job's PDF.

    :param dict manifest: The job's manifest.
    :param dict step_opts: workspace.run() step_opts.
    :returns: (workspace.run() result, the PDF's tag-pdf result)
    :rtype: tuple[dict, dict]
    :raises RuntimeError: If tag-pdf failed or produced no tagged PDF.
    """
    name = manifest["filename"]
    result = workspace.run(manifest["scratch"], {
        "steps": ["tag-pdf"], "step_opts": step_opts, "files": [name],
        "reporting_job_id": manifest["reporting_job_id"],
        "reporting_collection": manifest["reporting_collection"],
    })
    tag = result["items"][0]["steps"].get("tag-pdf") or {}
    if tag.get("status") == "error":
        raise RuntimeError(f"tag-pdf failed: {tag['error']}")
    pdf = (tag.get("pdfs") or {}).get(name) or {}
    if not pdf.get("path"):
        raise RuntimeError(f"tag-pdf produced no tagged PDF for {name}")
    return result, pdf


def _new_tags_step_opts(step_opts):
    """step_opts that make tag-pdf write new tags instead of keeping the PDF's own.

    In place, since keeping was only considered because every page has text;
    'skip_existing' off so the first attempt's outputs are replaced.

    :param dict step_opts: The job's step_opts.
    :rtype: dict
    """
    return {**step_opts, "tag-pdf": {**step_opts.get("tag-pdf", {}), "mode": "inplace", "skip_existing": False}}


def finish(job_id, opts={}):
    """Assemble, tag and validate the PDF, copy it to the job's output, and clean up.

    tag-pdf reads each page's cached results (see pages()) and does any page
    that isn't cached itself. The scratch folder is deleted whether or not
    this worked, unless the job (or opts) says to keep it.

    When init() expected tag-pdf to keep the PDF's own tags (so pages() did
    nothing) but tag-pdf replaced them, the first result lacks the per-page
    work (alt text, figures, ...): pages() is then run over every page and
    tag-pdf again, both in place with new tags.

    :param str job_id: Job id (see init()).
    :param dict opts: 'keep_scratch' (bool) — keep the scratch folder even if init() didn't say to.
    :returns: {"status": "success"|"partial", "input", "output", "scratch",
        **REMEDIATE_RESULT_FIELDS present in the tag-pdf result,
        "steps": {step: "success"|"partial"|"skipped"|"error: ..."}} —
        "partial" when any page range's step (bar tag-pdf-pages, whose misses
        tag-pdf makes up), or tag-pdf itself, wasn't a full success. Plus
        "existing_tags_rejected": True when the fallback above ran.
    :rtype: dict
    :raises LookupError: If there's no such job.
    :raises RuntimeError: If tag-pdf failed or produced no tagged PDF.
    """
    manifest = read_manifest(job_id)
    name, source, dest = manifest["filename"], manifest["input"], manifest["output"]
    rejected = False
    try:
        result, pdf = _tag(manifest, manifest["step_opts"])
        if manifest.get("keeps_existing_tags") and not (pdf.get("existing_tags") or {}).get("kept"):
            rejected = True
            utils.warn(f"{name}: tag-pdf replaced the existing tags after all; "
                       "running the page steps and tagging again")
            step_opts = _new_tags_step_opts(manifest["step_opts"])
            pages(job_id, {"force": True, "step_opts": step_opts})
            result, pdf = _tag(manifest, step_opts)

        utils.log(f"{name}: tagged PDF -> {dest}")
        fs.copy(pdf["path"], dest, {"replace": True})
        fs.add_derivative_link(dest, source, {"relation": accessibility.TAGGED_PDF_LINK_RELATION})
        steps = {**_merge_page_statuses(job_id), **_summary(result["items"][0]["steps"])}
    finally:
        _cleanup(manifest, opts)

    # tag-pdf-pages only warms caches: tag-pdf redoes (or fails on) any page it missed.
    status = result["status"]
    if any(_rank(v) < _rank("success") for step, v in steps.items() if step != "tag-pdf-pages"):
        status = "partial"
    return {
        "status": status, "input": source, "output": dest, "scratch": manifest["scratch"],
        **{field: pdf[field] for field in REMEDIATE_RESULT_FIELDS if field in pdf},
        "steps": steps,
        **({"existing_tags_rejected": True} if rejected else {}),
    }


def run(source, dest, opts={}):
    """Remediate one PDF in one process: init(), pages() over every page, finish().

    :param str source: See init().
    :param str dest: See init().
    :param dict opts: init()'s opts.
    :returns: finish()'s result.
    :rtype: dict
    :raises ValueError: On a bad source/dest or step list.
    :raises RuntimeError: If every per-page step failed, or tag-pdf failed.
    """
    job = init(source, dest, opts)
    try:
        pages(job["job_id"])
    except Exception:
        _cleanup({"scratch": job["scratch"], "keep_scratch": bool(opts.get("keep_scratch"))})
        raise
    return finish(job["job_id"])
