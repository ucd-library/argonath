import json

from typer.testing import CliRunner

from digtk.lib import items
from digtk.main import app
from digtk.models import workspace as workspace_model

runner = CliRunner()


def last_json_line(output):
    return json.loads(output.strip().splitlines()[-1])


def test_run_splits_steps_and_builds_step_opts(monkeypatch):
    seen = {}
    monkeypatch.setattr(workspace_model, "run",
                         lambda target, opts={}: seen.update(target=target, opts=opts) or {"status": "success"})

    result = runner.invoke(app, [
        "workspace", "run", "./scans", "--steps", "ocr, tag-pdf",
        "--no-vision", "--tables", "--min-conf", "60", "--folder", "box-12",
        "--strict", "--lookahead", "80", "--ocr-enhance", "gray", "--long", "--paragraphs", "--correct", "--skip-existing",
        "--mode", "inplace", "--ocr-text-pages", "--figures", "--geometry", "qwen",
        "--reporting-job-id", "run-1",
    ])

    assert result.exit_code == 0, result.output
    assert seen["target"] == "./scans"
    assert seen["opts"]["steps"] == ["ocr", "tag-pdf"]
    assert seen["opts"]["step_opts"]["ocr"]["vision"] is False
    assert seen["opts"]["step_opts"]["ocr"]["enhance"] == "gray"
    assert seen["opts"]["step_opts"]["alt-text"]["want_long"] is True
    assert seen["opts"]["step_opts"]["ocr"]["skip_existing"] is True
    tag_opts = seen["opts"]["step_opts"]["tag-pdf"]
    assert seen["opts"]["step_opts"]["pdf-build"] == {
        k: v for k, v in tag_opts.items() if k not in ("mode", "embed_fonts")}
    assert seen["opts"]["step_opts"]["ocr"]["ocr_text_pages"] is True
    assert seen["opts"]["step_opts"]["figures"] == {"collection_context": "", "max_alt_chars": 150}
    assert seen["opts"]["step_opts"]["tag-pdf"] == {
        "lang": "en-US", "tables": True, "strict": True, "lookahead": 80, "paragraphs": True,
        "reuse_ocr": True, "correct": True, "skip_existing": True, "figures": True, "geometry": "qwen",
        "mode": "inplace", "embed_fonts": True,
        "min_conf": 60.0, "validate": True, "enhance": "gray",
    }
    assert seen["opts"]["folder"] == "box-12"
    assert seen["opts"]["reporting_job_id"] == "run-1"
    assert seen["opts"]["files"] == []


def test_run_file_option_is_repeatable(monkeypatch):
    seen = {}
    monkeypatch.setattr(workspace_model, "run",
                         lambda target, opts={}: seen.update(opts=opts) or {"status": "success"})

    result = runner.invoke(app, ["workspace", "run", "cask:/workspace/jdoe/box-12/source", "--steps", "ocr",
                                 "--file", "a.tif", "--file", "b.pdf"])

    assert result.exit_code == 0, result.output
    assert seen["opts"]["files"] == ["a.tif", "b.pdf"]


def test_ls_returns_folders(monkeypatch):
    folders = [{"username": "jdoe", "folder": "box-12", "key": "workspace/jdoe/box-12", "path": "cask:/workspace/jdoe/box-12"}]
    monkeypatch.setattr(workspace_model, "list_folders", lambda opts={}: folders)

    result = runner.invoke(app, ["workspace", "ls"])

    assert result.exit_code == 0
    assert last_json_line(result.output) == {"status": "success", "folders": folders}


def test_run_routes_errors_through_utils_error(monkeypatch):
    def raises(target, opts={}):
        raise ValueError("steps must be a non-empty subset")
    monkeypatch.setattr(workspace_model, "run", raises)

    result = runner.invoke(app, ["workspace", "run", "./scans", "--steps", "nope"])

    assert result.exit_code == 1
    assert last_json_line(result.output)["status"] == "error"


def test_items_lists_workspace_item_dirs(monkeypatch):
    monkeypatch.setattr(items, "list_workspace_items", lambda path: [f"{path}/source"])

    result = runner.invoke(app, ["workspace", "items", "cask:/workspace/jdoe/box-12"])

    assert result.exit_code == 0
    assert last_json_line(result.output) == {"status": "success", "items": ["cask:/workspace/jdoe/box-12/source"]}


def test_items_with_files_lists_each_items_files(monkeypatch):
    listing = [{"item": "cask:/workspace/jdoe/box-12/source", "files": ["a.tif", "b.pdf"]}]
    monkeypatch.setattr(workspace_model, "list_items", lambda path: listing)

    result = runner.invoke(app, ["workspace", "items", "cask:/workspace/jdoe/box-12", "--files"])

    assert result.exit_code == 0
    assert last_json_line(result.output) == {"status": "success", "items": listing}


def test_remediate_passes_paths_steps_and_tool_options(monkeypatch):
    seen = {}
    monkeypatch.setattr(workspace_model, "remediate_file",
                        lambda source, dest, opts={}: seen.update(source=source, dest=dest, opts=opts)
                        or {"status": "success"})

    result = runner.invoke(app, [
        "workspace", "remediate", "cask:/a/in.pdf", "cask:/a/out.pdf",
        "--doc-lang", "es", "--no-validate", "--mode", "rebuild", "--keep-scratch",
        "--reporting-job-id", "run-1",
    ])

    assert result.exit_code == 0, result.output
    assert seen["source"] == "cask:/a/in.pdf"
    assert seen["dest"] == "cask:/a/out.pdf"
    assert seen["opts"]["steps"] == ["alt-text", "tag-pdf"]
    assert seen["opts"]["keep_scratch"] is True
    assert seen["opts"]["reporting_job_id"] == "run-1"
    tag_opts = seen["opts"]["step_opts"]["tag-pdf"]
    assert tag_opts["lang"] == "es"
    assert tag_opts["validate"] is False
    assert tag_opts["mode"] == "rebuild"


def test_remediate_accepts_the_dagster_option_args(monkeypatch):
    """The Dagster op passes lib.tool_steps.option_args(); every flag must parse."""
    monkeypatch.setattr(workspace_model, "remediate_file", lambda source, dest, opts={}: {"status": "success"})
    result = runner.invoke(app, [
        "workspace", "remediate", "cask:/a/in.pdf", "cask:/a/out.pdf", "--steps", "alt-text,tag-pdf",
        "--max-px", "1400", "--lang", "eng", "--psm", "1", "--oem", "3", "--no-vision",
        "--max-alt-chars", "150", "--doc-lang", "en-US", "--no-tables", "--no-strict", "--no-paragraphs",
        "--no-reuse-ocr", "--no-correct", "--mode", "auto", "--no-figures", "--geometry", "tesseract",
        "--embed-fonts", "--lookahead", "40", "--min-conf", "0.0", "--validate",
        "--collection-context", "x", "--want-description", "--long", "--ocr-enhance", "auto",
        "--ocr-text-pages", "--skip-existing", "--reporting-job-id", "r", "--reporting-collection", "c",
    ])
    assert result.exit_code == 0, result.output


def test_remediate_routes_errors_through_utils_error(monkeypatch):
    def boom(source, dest, opts={}):
        raise ValueError("input and output must both be cask:/ paths")
    monkeypatch.setattr(workspace_model, "remediate_file", boom)
    result = runner.invoke(app, ["workspace", "remediate", "/x.pdf", "cask:/y.pdf"])
    assert result.exit_code != 0
    assert "cask:/ paths" in result.output
