"""
digtk workspace — run the root-level tools on scans before they have an ARK.

Stages local folders into /workspace/[username]/[folder]/source/, runs any
of the root-level tools over them (outputs land in that folder's
derivatives/), and pulls outputs back down for review. See digtk.models.workspace.

Subcommands:
  add      — stage a local folder into a workspace folder
  ls       — list workspace folders
  items    — list the item directories under a workspace path
  run       — run one or more tool steps over a folder, workspace path, or ARK
  remediate — make one CaskFS PDF accessible, writing the tagged PDF to another CaskFS path
  pull      — download a CaskFS directory (e.g. review sheets) to local disk
"""
import subprocess
from typing import Annotated

import typer

from digtk.lib import items, utils
from digtk.lib.config import (
    CONFIG,
    AltMaxCharsOption,
    AltWantDescriptionOption,
    AltWantLongOption,
    OcrEnhanceOption,
    EmbedFontsOption,
    OcrTextPagesOption,
    FiguresOption,
    GeometryOption,
    SkipExistingOption,
    TagModeOption,
    OcrLangOption,
    OcrOemOption,
    OcrPsmOption,
    ReportingCollectionOption,
    ReportingJobIdOption,
    SplitMaxPxOption,
    TargetArgument,
    WorkspaceFolderOption,
    WorkspaceUserOption,
)
from digtk.models import workspace

app = typer.Typer(help="Run the root-level tools on staged workspace folders.", no_args_is_help=True)

# CalledProcessError: `cask cp` failing while staging a local folder.
_ERRORS = (LookupError, OSError, RuntimeError, ValueError, subprocess.CalledProcessError)


@app.command()
def add(
    source: Annotated[str, typer.Argument(help="Local folder to upload.")],
    folder: WorkspaceFolderOption = None,
    user: WorkspaceUserOption = None,
    replace: Annotated[bool, typer.Option(help="Replace files that already exist.")] = False,
):
    """Stage a local folder into a workspace folder's source/ directory.

    Re-running over the same folder only uploads what changed.
    """
    try:
        root = workspace.stage(source, opts={"folder": folder, "username": user, "replace": replace})
        utils.result({"status": "success", "source": source, "dest": root})
    except _ERRORS as e:
        utils.error(str(e))


@app.command("ls")
def ls(user: Annotated[str | None, typer.Option(help="Only this user's folders.")] = None):
    """List workspace folders (used by Dagster's workspace partition sensor)."""
    try:
        folders = workspace.list_folders(opts={"username": user})
        for c in folders:
            utils.log(f"{c['key']}  ({c['path']})")
        utils.result({"status": "success", "folders": folders})
    except _ERRORS as e:
        utils.error(str(e))


@app.command("items")
def items_cmd(
    path: Annotated[str, typer.Argument(help="Workspace path, e.g. cask:/workspace/<user>/<folder>.")],
    files: Annotated[bool, typer.Option(
        "--files", help="Also list each item's image/PDF files (what Dagster fans out over, one step per file).",
    )] = False,
):
    """List the item directories under a workspace path (used by Dagster's
    workspace_process to fan out its steps)."""
    try:
        if files:
            found = workspace.list_items(path)
            for entry in found:
                utils.log(f"{entry['item']}  ({len(entry['files'])} file(s))")
            utils.result({"status": "success", "items": found})
        item_dirs = items.list_workspace_items(path)
        for item_dir in item_dirs:
            utils.log(item_dir)
        utils.result({"status": "success", "items": item_dirs})
    except _ERRORS as e:
        utils.error(str(e))


def _split_steps(steps):
    """
    :param str steps: Comma-separated step names.
    :returns: The names, stripped, empty ones dropped.
    :rtype: list[str]
    """
    return [s.strip() for s in steps.split(",") if s.strip()]


def _step_opts(o):
    """workspace.run()'s step_opts from the tool options `run` and `remediate` share.

    :param dict o: The command's arguments (its locals()).
    :returns: {step: opts}.
    :rtype: dict
    """
    tag_opts = {
        "lang": o["doc_lang"], "tables": o["tables"], "strict": o["strict"], "lookahead": o["lookahead"],
        "paragraphs": o["paragraphs"], "reuse_ocr": o["reuse_ocr"], "correct": o["correct"],
        "min_conf": o["min_conf"], "validate": o["validate"], "enhance": o["ocr_enhance"],
        "skip_existing": o["skip_existing"], "figures": o["figures"], "geometry": o["geometry"],
    }
    return {
        "split-detect": {"max_px": o["max_px"]},
        "ocr": {
            "lang": o["lang"], "psm": o["psm"], "oem": o["oem"], "vision": o["vision"],
            "enhance": o["ocr_enhance"], "skip_existing": o["skip_existing"],
            "ocr_text_pages": o["ocr_text_pages"],
        },
        "alt-text": {
            "collection_context": o["collection_context"],
            "want_description": o["want_description"],
            "want_long": o["want_long"],
            "max_alt_chars": o["max_alt_chars"],
            "skip_existing": o["skip_existing"],
        },
        "figures": {"collection_context": o["collection_context"], "max_alt_chars": o["max_alt_chars"]},
        "pdf-build": tag_opts,
        "tag-pdf": {**tag_opts, "mode": o["mode"], "embed_fonts": o["embed_fonts"]},
    }


@app.command()
def run(
    target: TargetArgument,
    steps: Annotated[str, typer.Option(
        help=f"Comma-separated steps to run, always in this order: {','.join(workspace.STEP_ORDER)}. "
             "Run split-detect and split-apply separately to review gutters.json in between.",
    )],
    file: Annotated[list[str] | None, typer.Option(
        "--file", help="Only process this source file of each item (repeatable). "
                       "Folder steps (split-detect, split-apply, pdf-build) are skipped.",
    )] = None,
    folder: WorkspaceFolderOption = None,
    user: WorkspaceUserOption = None,
    max_px: SplitMaxPxOption = CONFIG["split"]["max_px"],
    lang: OcrLangOption = CONFIG["ocr"]["lang"],
    psm: OcrPsmOption = CONFIG["ocr"]["psm"],
    oem: OcrOemOption = CONFIG["ocr"]["oem"],
    vision: Annotated[bool, typer.Option(help="ocr: also run Qwen vision OCR for the transcript.")] = True,
    ocr_enhance: OcrEnhanceOption = None,
    collection_context: Annotated[str, typer.Option(help="alt-text: collection-specific prompt context.")] = "",
    want_description: AltWantDescriptionOption = CONFIG["alt"]["want_description"],
    want_long: AltWantLongOption = CONFIG["alt"]["want_long"],
    max_alt_chars: AltMaxCharsOption = CONFIG["alt"]["max_chars"],
    doc_lang: Annotated[str, typer.Option(help="tag-pdf: document language (BCP-47, e.g. en-US).")] = "en-US",
    tables: Annotated[bool, typer.Option(help="tag-pdf: vision layout pass to tag data tables.")] = False,
    strict: Annotated[bool, typer.Option(help="tag-pdf: demote unmatched lines to artifacts.")] = False,
    paragraphs: Annotated[bool, typer.Option(help="tag-pdf: one paragraph per layout text block.")] = False,
    reuse_ocr: Annotated[bool, typer.Option(help="tag-pdf: reuse the ocr step's word boxes when they match.")] = True,
    correct: Annotated[bool, typer.Option(help="tag-pdf: fix text-layer spelling from the vision transcript.")] = False,
    skip_existing: SkipExistingOption = False,
    mode: TagModeOption = "auto",
    embed_fonts: EmbedFontsOption = True,
    ocr_text_pages: OcrTextPagesOption = False,
    figures: FiguresOption = False,
    geometry: GeometryOption = "tesseract",
    lookahead: Annotated[int, typer.Option(
        help="tag-pdf: how far a layout block may match past the cursor.",
    )] = CONFIG["accessibility"]["tag_lookahead"],
    min_conf: Annotated[float, typer.Option(
        "--min-conf", help="tag-pdf: drop hOCR words below this confidence (0-100) from the text layer.",
    )] = CONFIG["accessibility"]["min_word_confidence"],
    validate: Annotated[bool, typer.Option(help="tag-pdf: run veraPDF on the tagged PDF.")] = True,
    reporting_job_id: ReportingJobIdOption = None,
    reporting_collection: ReportingCollectionOption = None,
):
    """Run one or more tool steps over every item a target covers.

    TARGET can be a local folder (staged into workspace first), a
    cask:/workspace/... path, or an ARK. A step that doesn't apply to an
    item (e.g. tag-pdf on a folder of images) is skipped for that item.
    """
    try:
        utils.result(workspace.run(target, opts={
            "steps": _split_steps(steps),
            "step_opts": _step_opts(locals()),
            "files": file or [],
            "folder": folder, "username": user,
            "reporting_job_id": reporting_job_id, "reporting_collection": reporting_collection,
        }))
    except _ERRORS as e:
        utils.error(str(e))


@app.command()
def remediate(
    input_pdf: Annotated[str, typer.Argument(metavar="INPUT", help="cask:/ path of the PDF to remediate.")],
    output_pdf: Annotated[str, typer.Argument(metavar="OUTPUT", help="cask:/ path to write the tagged PDF to.")],
    steps: Annotated[str, typer.Option(
        help="Comma-separated steps to run; must include tag-pdf. "
             f"Any of: {','.join(s for s in workspace.STEP_ORDER if s not in workspace.FOLDER_STEPS)}.",
    )] = ",".join(workspace.REMEDIATE_STEPS),
    keep_scratch: Annotated[bool, typer.Option(
        help="Keep the scratch folder (/workspace/_scratch/<job id>) for debugging.",
    )] = False,
    max_px: SplitMaxPxOption = CONFIG["split"]["max_px"],
    lang: OcrLangOption = CONFIG["ocr"]["lang"],
    psm: OcrPsmOption = CONFIG["ocr"]["psm"],
    oem: OcrOemOption = CONFIG["ocr"]["oem"],
    vision: Annotated[bool, typer.Option(help="ocr: also run Qwen vision OCR for the transcript.")] = True,
    ocr_enhance: OcrEnhanceOption = None,
    collection_context: Annotated[str, typer.Option(help="alt-text: collection-specific prompt context.")] = "",
    want_description: AltWantDescriptionOption = CONFIG["alt"]["want_description"],
    want_long: AltWantLongOption = CONFIG["alt"]["want_long"],
    max_alt_chars: AltMaxCharsOption = CONFIG["alt"]["max_chars"],
    doc_lang: Annotated[str, typer.Option(help="tag-pdf: document language (BCP-47, e.g. en-US).")] = "en-US",
    tables: Annotated[bool, typer.Option(help="tag-pdf: vision layout pass to tag data tables.")] = False,
    strict: Annotated[bool, typer.Option(help="tag-pdf: demote unmatched lines to artifacts.")] = False,
    paragraphs: Annotated[bool, typer.Option(help="tag-pdf: one paragraph per layout text block.")] = False,
    reuse_ocr: Annotated[bool, typer.Option(help="tag-pdf: reuse the ocr step's word boxes when they match.")] = True,
    correct: Annotated[bool, typer.Option(help="tag-pdf: fix text-layer spelling from the vision transcript.")] = False,
    skip_existing: SkipExistingOption = False,
    mode: TagModeOption = "auto",
    embed_fonts: EmbedFontsOption = True,
    ocr_text_pages: OcrTextPagesOption = False,
    figures: FiguresOption = False,
    geometry: GeometryOption = "tesseract",
    lookahead: Annotated[int, typer.Option(
        help="tag-pdf: how far a layout block may match past the cursor.",
    )] = CONFIG["accessibility"]["tag_lookahead"],
    min_conf: Annotated[float, typer.Option(
        "--min-conf", help="tag-pdf: drop hOCR words below this confidence (0-100) from the text layer.",
    )] = CONFIG["accessibility"]["min_word_confidence"],
    validate: Annotated[bool, typer.Option(help="tag-pdf: run veraPDF on the tagged PDF.")] = True,
    reporting_job_id: ReportingJobIdOption = None,
    reporting_collection: ReportingCollectionOption = None,
):
    """Make one CaskFS PDF accessible and write the tagged PDF to OUTPUT.

    Copies INPUT into a scratch workspace folder, runs the steps there (alt
    text and tag-pdf by default: OCR text layer, PDF/UA-1 tags, veraPDF
    check), copies the tagged PDF to OUTPUT with lineage back to INPUT, and
    deletes the scratch folder. The result includes the veraPDF outcome.
    """
    try:
        utils.result(workspace.remediate_file(input_pdf, output_pdf, opts={
            "steps": _split_steps(steps),
            "step_opts": _step_opts(locals()),
            "keep_scratch": keep_scratch,
            "reporting_job_id": reporting_job_id, "reporting_collection": reporting_collection,
        }))
    except _ERRORS as e:
        utils.error(str(e))


@app.command()
def pull(
    path: Annotated[str, typer.Argument(help="CaskFS directory, e.g. cask:/workspace/<user>/<folder>/derivatives.")],
    dest: Annotated[str, typer.Argument(help="Local directory to download into.")],
):
    """Download every file at or under a CaskFS directory, keeping its layout."""
    try:
        result = workspace.pull(path, dest)
        utils.log(f"Downloaded {len(result['files'])} file(s) to {dest}")
        utils.result(result)
    except _ERRORS as e:
        utils.error(str(e))

