"""
digtk remediate-pdf — make one CaskFS PDF accessible, writing the tagged PDF
to another CaskFS path. See digtk.models.remediation.

Subcommands:
  run     — the whole job in one process (init, page over every page, finish)
  init    — stage the PDF into a scratch folder and record the job's tool options
  page    — run the per-page steps for a page range (run several at once)
  finish  — assemble, tag and validate the PDF, copy it out, delete the scratch folder

Tool options are given to `run` or `init` only; `page` and `finish` read them
back from the job, so every process of a job uses the same ones.
"""
import subprocess
from typing import Annotated

import typer

from digtk.commands.workspace import split_steps, step_opts_from
from digtk.lib import utils
from digtk.lib.config import (
    CONFIG,
    AltMaxCharsOption,
    AltWantDescriptionOption,
    AltWantLongOption,
    EmbedFontsOption,
    FiguresOption,
    GeometryOption,
    OcrEnhanceOption,
    OcrLangOption,
    OcrOemOption,
    OcrPsmOption,
    OcrTextPagesOption,
    ReportingCollectionOption,
    ReportingJobIdOption,
    SkipExistingOption,
    SplitMaxPxOption,
    TagModeOption,
)
from digtk.models import remediation, workspace

app = typer.Typer(help="Make one CaskFS PDF accessible, in one go or page range by page range.",
                  no_args_is_help=True)

# CalledProcessError: pdfinfo failing to count pages.
_ERRORS = (LookupError, OSError, RuntimeError, ValueError, subprocess.CalledProcessError)

InputArgument = Annotated[str, typer.Argument(metavar="INPUT", help="cask:/ path of the PDF to remediate.")]
OutputArgument = Annotated[str, typer.Argument(metavar="OUTPUT", help="cask:/ path to write the tagged PDF to.")]
JobIdArgument = Annotated[str, typer.Argument(help="Job id, from `remediate-pdf init`.")]
StepsOption = Annotated[str, typer.Option(
    help=f"Comma-separated steps to run; must include tag-pdf. Any of: {','.join(remediation.ALLOWED_STEPS)}.",
)]
JobIdOption = Annotated[str | None, typer.Option(
    help="Job id (names the scratch folder /workspace/_scratch/<job id>). "
         "Default: --reporting-job-id, else a random id.",
)]
KeepScratchOption = Annotated[bool, typer.Option(
    help="Keep the scratch folder (/workspace/_scratch/<job id>) for debugging.",
)]


def _job_opts(o):
    """remediation.init()'s opts from the tool options `run` and `init` share.

    :param dict o: The command's arguments (its locals()).
    :returns: init() opts.
    :rtype: dict
    """
    return {
        "steps": split_steps(o["steps"]),
        "step_opts": step_opts_from(o),
        "job_id": o["job_id"],
        "keep_scratch": o["keep_scratch"],
        "reporting_job_id": o["reporting_job_id"], "reporting_collection": o["reporting_collection"],
    }


@app.command()
def run(
    input_pdf: InputArgument,
    output_pdf: OutputArgument,
    steps: StepsOption = ",".join(remediation.REMEDIATE_STEPS),
    job_id: JobIdOption = None,
    keep_scratch: KeepScratchOption = False,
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
    Same as `init`, then `page` over every page, then `finish`.
    """
    try:
        utils.result(remediation.run(input_pdf, output_pdf, opts=_job_opts(locals())))
    except _ERRORS as e:
        utils.error(str(e))


@app.command()
def init(
    input_pdf: InputArgument,
    output_pdf: OutputArgument,
    steps: StepsOption = ",".join(remediation.REMEDIATE_STEPS),
    job_id: JobIdOption = None,
    keep_scratch: KeepScratchOption = False,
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
    """Start a job: stage INPUT into a scratch folder and record the tool options.

    Prints the job id and the PDF's page count; follow with `page` (one or
    more page ranges, in parallel if wanted) and then `finish`.
    """
    try:
        utils.result(remediation.init(input_pdf, output_pdf, opts=_job_opts(locals())))
    except _ERRORS as e:
        utils.error(str(e))


@app.command()
def page(
    job_id: JobIdArgument,
    pages: Annotated[str | None, typer.Option(
        "--pages", help="Pages to do, e.g. 3 or 1-5,9. Default: every page.",
    )] = None,
):
    """Run the job's per-page steps for a page range, caching each page's results.

    A page that fails is reported (status "partial") and left for `finish`.
    """
    try:
        selected = workspace.parse_pages(pages) if pages else None
        utils.result(remediation.pages(job_id, opts={"pages": selected}))
    except _ERRORS as e:
        utils.error(str(e))


@app.command()
def finish(
    job_id: JobIdArgument,
    keep_scratch: KeepScratchOption = False,
):
    """Assemble, tag and validate the PDF, copy it to the job's OUTPUT, and delete the scratch folder.

    Any page `page` didn't finish is done here. The result includes the
    veraPDF outcome.
    """
    try:
        utils.result(remediation.finish(job_id, opts={"keep_scratch": keep_scratch}))
    except _ERRORS as e:
        utils.error(str(e))
