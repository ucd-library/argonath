"""
workspace_pdf_remediation: make one PDF accessible, on demand. One cask:/ PDF
in (PdfRemediationConfig.input), one tagged PDF out (.output), for lots of
throwaway one-off requests (e.g. argonath's remediation service, behind
Samwise) that need no tracking beyond the run's own status.

Unpartitioned and a single op, so a launch runs straight away: no partition
to register, no sensor to wait for. remediate_pdf shells out to
`digtk remediate-pdf run <input> <output>` (digtk.models.remediation.run()),
which copies the PDF into a scratch workspace folder
(/workspace/_scratch/<run id>, which never becomes a workspace partition),
runs alt text and tag-pdf there, copies the tagged PDF to the output with
lineage back to the input, and deletes the scratch folder.

The run is tagged remediation/result with the tag-pdf outcome (veraPDF
compliance, rule counts, mode, fonts), so callers can read it from the run
without opening any files. Any other tags (e.g. who asked) are the launcher's.
"""
import json

from dagster import OpExecutionContext, job, op

from lib.configs import PdfRemediationConfig
from lib.fanout_batching import emit
from lib.tool_steps import FILE_STEP_FIELDS, option_args, ticked
from lib.utils import LLM_OP_TAGS, celery_job_executor, default_run_config, exec

# Run tag carrying the compact remediation result.
RESULT_TAG = "remediation/result"

# Dagster caps tag values; this keeps the result tag well under it.
_RESULT_TAG_MAX_LENGTH = 4000


def remediate_command(config, run_id):
    """The `digtk remediate-pdf run` command for a config.

    :param PdfRemediationConfig config: The run's config.
    :param str run_id: Dagster run id — names the scratch folder and the reporting rows.
    :returns: Command and arguments.
    :rtype: list[str]
    :raises ValueError: If input/output aren't cask:/ PDF paths or tag_pdf is off.
    """
    for name in ("input", "output"):
        value = getattr(config, name)
        if not value.startswith("cask:/") or not value.lower().endswith(".pdf"):
            raise ValueError(f"{name} must be a cask:/ path to a .pdf file, got {value!r}")
    steps = ticked(config, FILE_STEP_FIELDS)
    if "tag-pdf" not in steps:
        raise ValueError("tag_pdf must be on")
    cmd = ["digtk", "remediate-pdf", "run", config.input, config.output, "--steps", ",".join(steps)]
    if config.keep_scratch:
        cmd.append("--keep-scratch")
    return cmd + option_args(config) + ["--reporting-job-id", run_id, "--reporting-collection", "remediation"]


def result_tag(result):
    """The remediation/result tag value: the command's result minus its paths.

    :param dict result: `digtk remediate-pdf run`'s parsed JSON result.
    :returns: Compact JSON.
    :rtype: str
    """
    compact = {k: v for k, v in result.items() if k not in ("input", "output", "scratch")}
    value = json.dumps(compact, separators=(",", ":"))
    if len(value) > _RESULT_TAG_MAX_LENGTH:
        compact.pop("steps", None)
        value = json.dumps(compact, separators=(",", ":"))
    return value


# `digtk remediate-pdf run` calls the LLM (OCR, alt text), so this runs on the llm-worker pool.
@op(tags=LLM_OP_TAGS)
def remediate_pdf(context: OpExecutionContext, config: PdfRemediationConfig):
    """Remediate config.input into config.output and tag the run with the result.

    :param context: Dagster op execution context.
    :param config: PdfRemediationConfig.
    :returns: The command's result.
    :rtype: dict
    :raises ValueError: On a bad config.
    :raises DigtkCommandError: If remediation failed (the run fails with it).
    """
    cmd = remediate_command(config, context.run_id)
    try:
        result = exec(cmd)
    except Exception as e:
        emit(context, "remediate_pdf", config.input, None, status="failed", error=str(e))
        raise
    context.instance.add_run_tags(context.run_id, {RESULT_TAG: result_tag(result)})
    emit(context, "remediate_pdf", config.input, result, output=config.output,
         compliant=result.get("compliant"), failed_rules=result.get("failed_rules"))
    return result


@job(
    # "dagster/max_runtime": "0": no duration-based auto-cancel; a long scanned
    # PDF can take a while. Dead-run detection still applies.
    tags={"group": "remediation", "dagster/max_runtime": "0"},
    executor_def=celery_job_executor(),
    config=default_run_config({"remediate_pdf": PdfRemediationConfig}),
)
def workspace_pdf_remediation():
    """Make one PDF accessible (OCR text layer, PDF/UA-1 tags, alt text, veraPDF
    check): set `input` to a cask:/ PDF and `output` to where the tagged PDF
    should go. Runs straight away; the run's remediation/result tag holds the outcome.
    """
    remediate_pdf()
