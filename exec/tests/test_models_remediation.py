import json
from types import SimpleNamespace

import pytest

from digtk.lib import fs, pdf_render
from digtk.models import accessibility, remediation, workspace

SCRATCH = "cask:/workspace/_scratch/run-1"
SOURCE = "cask:/bronze/g/c/report.pdf"
DEST = "cask:/workspace/jdoe/r/output/report.pdf"
TAGGED = f"{SCRATCH}/derivatives/accessibility/report.pdf/tagged.pdf"


def _tag_pdf_result():
    return {"status": "success", "items": [{"item": "x", "ark": None, "steps": {
        "tag-pdf": {"status": "success", "pdfs": {"report.pdf": {
            "path": TAGGED, "compliant": True, "passed_rules": 106, "failed_rules": 0,
            "mode": "inplace", "pages": 3,
        }}},
    }}]}


def _page_result(steps=None):
    return {"status": "success", "items": [{"item": "x", "ark": None, "steps": steps or {
        "alt-text": {"status": "success"}, "tag-pdf-pages": {"status": "success"},
    }}]}


@pytest.fixture
def cask(monkeypatch):
    """In-memory CaskFS for fs.copy/write/read/ls/delete/add_derivative_link,
    plus a workspace.run() stub; returns the store and recorded calls."""
    state = {"files": {}, "copy": [], "link": [], "delete": [], "run": [],
             "page_result": _page_result(), "tag_result": _tag_pdf_result(),
             "keeps_tags": False, "keeps_calls": []}

    def fake_copy(src, dest, opts={}):
        state["copy"].append((src, dest, opts))
        state["files"][dest] = state["files"].get(src, b"%PDF")

    def fake_write(path, data=None, src=None, opts={}):
        state["files"][path] = data if data is not None else state["files"].get(src, b"")

    def fake_read(path, opts={}):
        if path not in state["files"]:
            raise FileNotFoundError(path)
        return state["files"][path]

    def fake_ls(path, opts={}):
        prefix = path.rstrip("/") + "/"
        names = sorted({p[len(prefix):].split("/")[0] for p in state["files"] if p.startswith(prefix)})
        return [SimpleNamespace(name=n, kind="file", path=f"{prefix}{n}") for n in names]

    def fake_delete(path, opts={}):
        state["delete"].append((path, opts))
        for p in [p for p in state["files"] if p.startswith(path.rstrip("/") + "/")]:
            del state["files"][p]

    def fake_run(target, opts={}):
        state["run"].append((target, opts))
        result = state["tag_result"] if opts["steps"] == ["tag-pdf"] else state["page_result"]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(fs, "copy", fake_copy)
    monkeypatch.setattr(fs, "write", fake_write)
    monkeypatch.setattr(fs, "read", fake_read)
    monkeypatch.setattr(fs, "ls", fake_ls)
    monkeypatch.setattr(fs, "delete", fake_delete)
    monkeypatch.setattr(fs, "add_derivative_link",
                        lambda path, source, opts={}: state["link"].append((path, source, opts)))
    monkeypatch.setattr(pdf_render, "page_count", lambda path, opts={}: 12)
    monkeypatch.setattr(workspace, "run", fake_run)
    monkeypatch.setattr(accessibility, "likely_keeps_existing_tags",
                        lambda path, opts={}: state["keeps_calls"].append(opts) or state["keeps_tags"])
    return state


def _init(opts=None):
    return remediation.init(SOURCE, DEST, {"reporting_job_id": "run-1", **(opts or {})})


# --- init ----------------------------------------------------------------------

def test_init_stages_the_pdf_and_writes_the_manifest(cask):
    result = _init({"step_opts": {"tag-pdf": {"lang": "es"}}, "steps": ["tag-pdf", "alt-text"]})

    assert result == {"status": "success", "job_id": "run-1", "scratch": SCRATCH, "input": SOURCE,
                      "output": DEST, "filename": "report.pdf", "pages": 12,
                      "keeps_existing_tags": False}
    assert cask["copy"] == [(SOURCE, f"{SCRATCH}/source/report.pdf", {"replace": True})]
    manifest = remediation.read_manifest("run-1")
    assert manifest["steps"] == ["alt-text", "tag-pdf"]  # put in step order
    assert manifest["step_opts"] == {"tag-pdf": {"lang": "es"}}
    assert manifest["pages"] == 12
    assert manifest["keep_scratch"] is False
    assert manifest["reporting_job_id"] == "run-1"


def test_init_job_id_wins_over_reporting_job_id(cask):
    assert _init({"job_id": "mine"})["scratch"] == "cask:/workspace/_scratch/mine"


def test_init_cleans_up_when_counting_pages_fails(cask, monkeypatch):
    def broken(path, opts={}):
        raise pdf_render.PdfError(path, "not a PDF")
    monkeypatch.setattr(pdf_render, "page_count", broken)

    with pytest.raises(pdf_render.PdfError):
        _init()
    assert cask["delete"] == [(SCRATCH, {"directory": True})]


@pytest.mark.parametrize("source,dest,opts", [
    ("/local/in.pdf", "cask:/a/out.pdf", {}),
    ("cask:/a/in.pdf", "/local/out.pdf", {}),
    ("cask:/a/in.tif", "cask:/a/out.pdf", {}),
    ("cask:/a/in.pdf", "cask:/a/out", {}),
    ("cask:/a/in.pdf", "cask:/a/in.pdf", {}),
    ("cask:/a/in.pdf", "cask:/a/out.pdf", {"steps": ["alt-text"]}),
    ("cask:/a/in.pdf", "cask:/a/out.pdf", {"steps": ["split-detect", "tag-pdf"]}),
    ("cask:/a/in.pdf", "cask:/a/out.pdf", {"steps": ["tag-pdf-pages", "tag-pdf"]}),
])
def test_init_rejects_bad_input(cask, source, dest, opts):
    with pytest.raises(ValueError):
        remediation.init(source, dest, opts)
    assert cask["copy"] == [] and cask["run"] == []


# --- pages ---------------------------------------------------------------------

def test_pages_runs_per_page_steps_with_the_manifest_options(cask):
    _init({"step_opts": {"tag-pdf": {"lang": "es"}}, "reporting_collection": "remediation"})

    result = remediation.pages("run-1", {"pages": {1, 2, 3, 5}})

    target, opts = cask["run"][0]
    assert target == SCRATCH
    assert opts["steps"] == ["alt-text", "tag-pdf-pages"]
    assert opts["step_opts"] == {"tag-pdf": {"lang": "es"}}
    assert opts["files"] == ["report.pdf"]
    assert opts["pages"] == {1, 2, 3, 5}
    assert opts["reporting_job_id"] == "run-1"
    assert opts["reporting_collection"] == "remediation"
    assert result == {"status": "success", "job_id": "run-1", "pages": "1-3,5",
                      "steps": {"alt-text": "success", "tag-pdf-pages": "success"}}
    assert json.loads(cask["files"][f"{SCRATCH}/remediation/pages-1-3_5.json"]) == result


def test_pages_defaults_to_every_page(cask):
    _init()
    assert remediation.pages("run-1")["pages"] == "all"
    assert cask["run"][0][1]["pages"] == set()


def test_pages_rejects_pages_past_the_end(cask):
    _init()
    with pytest.raises(ValueError, match="13 past the end of the 12-page PDF"):
        remediation.pages("run-1", {"pages": {12, 13}})
    assert cask["run"] == []


def test_pages_records_a_total_failure_before_raising(cask):
    _init()
    cask["page_result"] = RuntimeError("every step failed (2): Samwise down")

    with pytest.raises(RuntimeError, match="Samwise down"):
        remediation.pages("run-1", {"pages": {4}})
    status = json.loads(cask["files"][f"{SCRATCH}/remediation/pages-4.json"])
    assert status["status"] == "error"
    assert status["steps"]["alt-text"].startswith("error: every step failed")


def test_pages_needs_an_initialized_job(cask):
    with pytest.raises(LookupError, match="no remediation job 'nope'"):
        remediation.pages("nope")


# --- finish --------------------------------------------------------------------

def test_finish_tags_copies_out_links_and_cleans_up(cask):
    _init()
    remediation.pages("run-1", {"pages": {1, 2, 3, 4, 5, 6}})
    remediation.pages("run-1", {"pages": {7, 8, 9, 10, 11, 12}})

    result = remediation.finish("run-1")

    target, opts = cask["run"][-1]
    assert (target, opts["steps"], opts["files"]) == (SCRATCH, ["tag-pdf"], ["report.pdf"])
    assert cask["copy"][-1] == (TAGGED, DEST, {"replace": True})
    assert cask["link"] == [(DEST, SOURCE, {"relation": accessibility.TAGGED_PDF_LINK_RELATION})]
    assert cask["delete"] == [(SCRATCH, {"directory": True})]
    assert result == {
        "status": "success", "input": SOURCE, "output": DEST, "scratch": SCRATCH,
        "compliant": True, "passed_rules": 106, "failed_rules": 0, "mode": "inplace",
        "steps": {"alt-text": "success", "tag-pdf-pages": "success", "tag-pdf": "success"},
    }


def test_finish_reports_the_worst_page_range_status(cask):
    _init()
    remediation.pages("run-1", {"pages": {1}})
    cask["page_result"] = _page_result({"alt-text": {"status": "partial"},
                                        "tag-pdf-pages": {"status": "error", "error": "tesseract"}})
    remediation.pages("run-1", {"pages": {2}})

    result = remediation.finish("run-1")

    assert result["steps"] == {"alt-text": "partial", "tag-pdf-pages": "error: tesseract", "tag-pdf": "success"}
    assert result["status"] == "partial"


def test_finish_ignores_tag_pdf_pages_misses_tag_pdf_made_up(cask):
    _init()
    cask["page_result"] = _page_result({"alt-text": {"status": "success"},
                                        "tag-pdf-pages": {"status": "partial"}})
    remediation.pages("run-1")

    assert remediation.finish("run-1")["status"] == "success"


def test_finish_cleans_up_when_tag_pdf_fails(cask):
    _init()
    cask["tag_result"]["items"][0]["steps"]["tag-pdf"] = {"status": "error", "error": "veraPDF crashed"}

    with pytest.raises(RuntimeError, match="veraPDF crashed"):
        remediation.finish("run-1")
    assert len(cask["copy"]) == 1  # only the staging copy; nothing copied out
    assert cask["link"] == []
    assert cask["delete"] == [(SCRATCH, {"directory": True})]


def test_finish_requires_a_tagged_pdf(cask):
    _init()
    cask["tag_result"]["items"][0]["steps"]["tag-pdf"] = {"skipped": "no pdf binaries"}
    with pytest.raises(RuntimeError, match="no tagged PDF"):
        remediation.finish("run-1")


def test_finish_keeps_scratch_when_the_job_or_caller_says_to(cask):
    _init({"keep_scratch": True})
    remediation.finish("run-1")
    assert cask["delete"] == []

    _init({"job_id": "j2"})
    remediation.finish("j2", {"keep_scratch": True})
    assert cask["delete"] == []


# --- run -----------------------------------------------------------------------

def test_run_is_init_then_every_page_then_finish(cask):
    result = remediation.run(SOURCE, DEST, {"reporting_job_id": "run-1"})

    assert [opts["steps"] for _, opts in cask["run"]] == [["alt-text", "tag-pdf-pages"], ["tag-pdf"]]
    assert cask["run"][0][1]["pages"] == set()
    assert result["status"] == "success"
    assert result["steps"] == {"alt-text": "success", "tag-pdf-pages": "success", "tag-pdf": "success"}
    assert cask["delete"] == [(SCRATCH, {"directory": True})]


def test_run_cleans_up_when_the_page_phase_raises(cask):
    cask["page_result"] = RuntimeError("every step failed")

    with pytest.raises(RuntimeError, match="every step failed"):
        remediation.run(SOURCE, DEST, {"reporting_job_id": "run-1"})
    assert cask["delete"] == [(SCRATCH, {"directory": True})]

    with pytest.raises(RuntimeError):
        remediation.run(SOURCE, DEST, {"job_id": "j2", "keep_scratch": True})
    assert len(cask["delete"]) == 1


# --- a PDF whose own tags tag-pdf keeps ------------------------------------------

def _tag_result_with(existing):
    result = _tag_pdf_result()
    result["items"][0]["steps"]["tag-pdf"]["pdfs"]["report.pdf"]["existing_tags"] = existing
    return result


KEPT = {"found": True, "kept": True, "problems": [], "figures": 1, "figures_without_alt": 0}
REJECTED = {"found": True, "kept": False, "problems": ["2 PDF/UA rule(s) still fail with the existing tags kept"],
            "figures": 1, "figures_without_alt": 0}


def test_init_records_whether_tag_pdf_keeps_the_existing_tags(cask):
    cask["keeps_tags"] = True

    result = _init({"step_opts": {"tag-pdf": {"mode": "auto", "embed_fonts": True}}})

    assert result["keeps_existing_tags"] is True
    assert remediation.read_manifest("run-1")["keeps_existing_tags"] is True
    assert cask["keeps_calls"] == [{"mode": "auto", "embed_fonts": True}]


def test_pages_does_nothing_when_the_existing_tags_are_kept(cask):
    cask["keeps_tags"] = True
    _init()

    result = remediation.pages("run-1", {"pages": {1, 2, 3}})

    assert cask["run"] == []
    assert result == {"status": "success", "job_id": "run-1", "pages": "1-3",
                      "steps": {"alt-text": "skipped", "tag-pdf-pages": "skipped"},
                      "skipped": remediation.KEPT_TAGS_SKIP}
    assert json.loads(cask["files"][f"{SCRATCH}/remediation/pages-1-3.json"]) == result


def test_pages_force_runs_even_when_the_existing_tags_are_kept(cask):
    cask["keeps_tags"] = True
    _init()

    remediation.pages("run-1", {"force": True, "step_opts": {"tag-pdf": {"mode": "inplace"}}})

    assert cask["run"][0][1]["step_opts"] == {"tag-pdf": {"mode": "inplace"}}


def test_finish_tags_once_when_the_existing_tags_are_kept(cask):
    cask["keeps_tags"] = True
    cask["tag_result"] = _tag_result_with(KEPT)
    _init()
    remediation.pages("run-1")

    result = remediation.finish("run-1")

    assert [opts["steps"] for _, opts in cask["run"]] == [["tag-pdf"]]
    assert result["status"] == "success" and result["existing_tags"] == KEPT
    assert result["steps"] == {"alt-text": "skipped", "tag-pdf-pages": "skipped", "tag-pdf": "success"}
    assert "existing_tags_rejected" not in result


def test_finish_does_the_page_work_when_the_existing_tags_are_rejected(cask, monkeypatch):
    cask["keeps_tags"] = True
    _init({"step_opts": {"tag-pdf": {"lang": "es", "skip_existing": True}}})
    remediation.pages("run-1", {"pages": {1, 2}})
    tag_results = [_tag_result_with(REJECTED), _tag_result_with({**REJECTED, "problems": []})]
    calls = []

    def fake_run(target, opts={}):
        calls.append(opts)
        return tag_results.pop(0) if opts["steps"] == ["tag-pdf"] else cask["page_result"]
    monkeypatch.setattr(workspace, "run", fake_run)

    result = remediation.finish("run-1")

    new_tags = {"tag-pdf": {"lang": "es", "skip_existing": False, "mode": "inplace"}}
    assert [(opts["steps"], opts["step_opts"]) for opts in calls] == [
        (["tag-pdf"], {"tag-pdf": {"lang": "es", "skip_existing": True}}),
        (["alt-text", "tag-pdf-pages"], new_tags),
        (["tag-pdf"], new_tags),
    ]
    assert calls[1]["pages"] == set()  # every page
    assert result["existing_tags_rejected"] is True and result["status"] == "success"
    assert result["steps"] == {"alt-text": "success", "tag-pdf-pages": "success", "tag-pdf": "success"}
    assert cask["copy"][-1] == (TAGGED, DEST, {"replace": True})
