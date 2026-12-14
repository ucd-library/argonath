import json

from typer.testing import CliRunner

from digtk.models.digital_website import es_schema
from digtk.main import app

runner = CliRunner()


def last_json_line(output):
    return json.loads(output.strip().splitlines()[-1])


def invoke(*args):
    return runner.invoke(app, ["--output", "json", "showcase", "es", *args])


def test_state_returns_webapp_result(monkeypatch):
    state = {"indexes": [{"index": "item-1.0.0", "version": "1.0.0", "docs": 3, "aliases": ["item-write"]}], "aliases": {}}
    report = ["Write aliases:", "  item  write -> item-1.0.0"]
    monkeypatch.setattr(es_schema, "state", lambda opts={}: state)
    monkeypatch.setattr(es_schema, "state_report", lambda result, opts={}: report)

    result = invoke("state")

    assert result.exit_code == 0
    assert "  item  write -> item-1.0.0" in result.output
    assert last_json_line(result.output) == {"status": "success", **state, "report": report}


def test_create_indexes_passes_options(monkeypatch):
    seen = {}

    def fake(version, opts={}):
        seen.update(opts, version=version)
        return {"version": "1.1.0", "indexes": [{"index": "item-1.1.0", "previousWriteIndex": "item-1.0.0"}]}
    monkeypatch.setattr(es_schema, "create_indexes", fake)

    result = invoke("create-indexes", "--schema-version", "1.1.0", "--force")

    assert result.exit_code == 0
    assert seen == {"version": "1.1.0", "force": True}
    assert last_json_line(result.output)["version"] == "1.1.0"


def test_create_indexes_refusal_is_an_error(monkeypatch):
    def refuse(version, opts={}):
        raise RuntimeError("schema 1.0.0 is not newer than the current 1.0.0")
    monkeypatch.setattr(es_schema, "create_indexes", refuse)

    result = invoke("create-indexes", "-s", "1.0.0")

    assert result.exit_code == 1
    assert last_json_line(result.output) == {"status": "error", "error": "schema 1.0.0 is not newer than the current 1.0.0"}


def test_create_indexes_requires_schema_version():
    result = invoke("create-indexes")
    assert result.exit_code != 0


def test_set_alias(monkeypatch):
    seen = []
    monkeypatch.setattr(es_schema, "set_write_aliases", lambda version, opts={}: seen.append(version) or {
        "version": version, "changed": True,
        "aliases": [{"alias": "item-write", "index": "item-1.1.0", "previous": ["item-1.0.0"]}],
    })

    result = invoke("set-alias", "--schema-version", "1.1.0")

    assert result.exit_code == 0
    assert seen == ["1.1.0"]


def test_copy_without_wait_returns_tasks(monkeypatch):
    copies = [{"model": "item", "source": "item-1.0.0", "dest": "item-1.1.0", "task": "n:1"}]
    monkeypatch.setattr(es_schema, "copy", lambda opts={}: {"completed": False, "copies": copies})

    result = invoke("copy")

    assert result.exit_code == 0
    assert last_json_line(result.output)["copies"] == copies


def test_copy_wait_passes_options(monkeypatch):
    seen = {}
    done = {"completed": True, "copies": [{"source": "item-1.0.0", "dest": "item-1.1.0", "created": 5, "versionConflicts": 0, "error": None}]}

    def fake(opts={}):
        seen.update({k: opts[k] for k in ("wait", "poll_interval", "source_version", "source_indexes")})
        return done
    monkeypatch.setattr(es_schema, "copy", fake)

    result = invoke("copy", "--source-version", "1.0.0", "--source-index", "item-123", "--wait", "--poll-interval", "3")

    assert result.exit_code == 0
    assert seen == {"wait": True, "poll_interval": 3.0, "source_version": "1.0.0", "source_indexes": ["item-123"]}
    assert last_json_line(result.output)["copies"][0]["created"] == 5


def test_copy_wait_fails_on_copy_error(monkeypatch):
    monkeypatch.setattr(es_schema, "copy", lambda opts={}: {
        "completed": True,
        "copies": [{"source": "item-1.0.0", "dest": "item-1.1.0", "error": "mapper_parsing_exception"}],
    })

    result = invoke("copy", "--wait")

    assert result.exit_code == 1
    assert "mapper_parsing_exception" in last_json_line(result.output)["error"]


def test_compare_fails_when_counts_short(monkeypatch):
    monkeypatch.setattr(es_schema, "compare", lambda opts={}: {
        "ok": False, "counts": [{"source": "item-1.0.0", "dest": "item-1.1.0", "sourceCount": 5, "destCount": 4, "ok": False}],
    })

    result = invoke("compare")

    assert result.exit_code == 1
    assert "fewer docs" in last_json_line(result.output)["error"]


def test_compare_ok(monkeypatch):
    counts = [{"source": "item-1.0.0", "dest": "item-1.1.0", "sourceCount": 5, "destCount": 5, "ok": True}]
    seen = {}
    monkeypatch.setattr(es_schema, "compare", lambda opts={}: seen.update(opts) or {"ok": True, "counts": counts})

    result = invoke("compare", "--source-version", "1.0.0")

    assert seen == {"source_version": "1.0.0", "source_indexes": []}

    assert result.exit_code == 0
    assert last_json_line(result.output)["counts"] == counts


def test_delete_indexes_requires_yes(monkeypatch):
    monkeypatch.setattr(es_schema, "delete_indexes", lambda opts={}: {"deleted": ["x"], "missing": []})

    result = invoke("delete-indexes", "--schema-version", "1.0.0")

    assert result.exit_code == 1
    assert "--yes" in last_json_line(result.output)["error"]


def test_delete_indexes_passes_version_and_indexes(monkeypatch):
    seen = {}

    def fake(opts={}):
        seen.update(opts)
        return {"deleted": ["item-1.0.0", "item-123"], "missing": []}
    monkeypatch.setattr(es_schema, "delete_indexes", fake)

    result = invoke("delete-indexes", "-s", "1.0.0", "--index", "item-123", "--yes")

    assert result.exit_code == 0
    assert seen == {"schema_version": "1.0.0", "indexes": ["item-123"]}
