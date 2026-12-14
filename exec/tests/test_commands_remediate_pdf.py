import json

import pytest
from typer.testing import CliRunner

from digtk.main import app
from digtk.models import remediation

runner = CliRunner()

# Every flag lib.tool_steps.option_args() can pass from the Dagster op.
DAGSTER_ARGS = [
    "--steps", "alt-text,tag-pdf",
    "--max-px", "1400", "--lang", "eng", "--psm", "1", "--oem", "3", "--no-vision",
    "--max-alt-chars", "150", "--doc-lang", "en-US", "--no-tables", "--no-strict", "--no-paragraphs",
    "--no-reuse-ocr", "--no-correct", "--mode", "auto", "--no-figures", "--geometry", "tesseract",
    "--embed-fonts", "--lookahead", "40", "--min-conf", "0.0", "--validate",
    "--collection-context", "x", "--want-description", "--long", "--ocr-enhance", "auto",
    "--ocr-text-pages", "--skip-existing", "--reporting-job-id", "r", "--reporting-collection", "c",
]


def last_json_line(output):
    return json.loads(output.strip().splitlines()[-1])


@pytest.mark.parametrize("command", ["run", "init"])
def test_run_and_init_pass_paths_steps_and_tool_options(monkeypatch, command):
    seen = {}
    monkeypatch.setattr(remediation, command,
                        lambda source, dest, opts={}: seen.update(source=source, dest=dest, opts=opts)
                        or {"status": "success"})

    result = runner.invoke(app, [
        "remediate-pdf", command, "cask:/a/in.pdf", "cask:/a/out.pdf",
        "--doc-lang", "es", "--no-validate", "--mode", "rebuild", "--keep-scratch",
        "--job-id", "j1", "--reporting-job-id", "run-1",
    ])

    assert result.exit_code == 0, result.output
    assert seen["source"] == "cask:/a/in.pdf"
    assert seen["dest"] == "cask:/a/out.pdf"
    assert seen["opts"]["steps"] == ["alt-text", "tag-pdf"]
    assert seen["opts"]["job_id"] == "j1"
    assert seen["opts"]["keep_scratch"] is True
    assert seen["opts"]["reporting_job_id"] == "run-1"
    tag_opts = seen["opts"]["step_opts"]["tag-pdf"]
    assert tag_opts["lang"] == "es"
    assert tag_opts["validate"] is False
    assert tag_opts["mode"] == "rebuild"


@pytest.mark.parametrize("command", ["run", "init"])
def test_run_and_init_accept_the_dagster_option_args(monkeypatch, command):
    monkeypatch.setattr(remediation, command, lambda source, dest, opts={}: {"status": "success"})
    result = runner.invoke(app, ["remediate-pdf", command, "cask:/a/in.pdf", "cask:/a/out.pdf", *DAGSTER_ARGS])
    assert result.exit_code == 0, result.output


def test_page_parses_the_page_selection(monkeypatch):
    seen = {}
    monkeypatch.setattr(remediation, "pages",
                        lambda job_id, opts={}: seen.update(job_id=job_id, opts=opts) or {"status": "success"})

    result = runner.invoke(app, ["remediate-pdf", "page", "j1", "--pages", "1-3,9"])

    assert result.exit_code == 0, result.output
    assert seen == {"job_id": "j1", "opts": {"pages": {1, 2, 3, 9}}}
    assert last_json_line(result.output) == {"status": "success"}


def test_page_defaults_to_every_page(monkeypatch):
    seen = {}
    monkeypatch.setattr(remediation, "pages", lambda job_id, opts={}: seen.update(opts=opts) or {"status": "success"})
    result = runner.invoke(app, ["remediate-pdf", "page", "j1"])
    assert result.exit_code == 0, result.output
    assert seen["opts"] == {"pages": None}


def test_page_rejects_a_bad_selection(monkeypatch):
    monkeypatch.setattr(remediation, "pages", lambda job_id, opts={}: pytest.fail("should not run"))
    result = runner.invoke(app, ["remediate-pdf", "page", "j1", "--pages", "5-2"])
    assert result.exit_code != 0
    assert "bad page range" in result.output


def test_finish_passes_job_and_keep_scratch(monkeypatch):
    seen = {}
    monkeypatch.setattr(remediation, "finish",
                        lambda job_id, opts={}: seen.update(job_id=job_id, opts=opts) or {"status": "success"})
    result = runner.invoke(app, ["remediate-pdf", "finish", "j1", "--keep-scratch"])
    assert result.exit_code == 0, result.output
    assert seen == {"job_id": "j1", "opts": {"keep_scratch": True}}


def test_errors_route_through_utils_error(monkeypatch):
    def boom(source, dest, opts={}):
        raise ValueError("input and output must both be cask:/ paths")
    monkeypatch.setattr(remediation, "run", boom)
    result = runner.invoke(app, ["remediate-pdf", "run", "/x.pdf", "cask:/y.pdf"])
    assert result.exit_code != 0
    assert "cask:/ paths" in result.output


def test_workspace_remediate_is_gone():
    result = runner.invoke(app, ["workspace", "remediate", "cask:/a/in.pdf", "cask:/a/out.pdf"])
    assert result.exit_code != 0
