"""
digtk showcase es (schema commands) — manage the showcase's versioned Elasticsearch indexes
directly against Elasticsearch (see digtk.models.digital_website.es_schema).

Every model shares one schema version, given on the command line; indexes are
named <model>-<version>. digtk writes <model>-write; the website reads the
version its ES_SCHEMA_VERSION env names. Settings and mappings come from the
website's index configs in cask:/gold/<project>/elasticsearch/<version>/.

Subcommands:
  state           — list write aliases, then indexes with versions, doc counts and aliases
  create-indexes  — create <model>-<version> for every model
  set-alias       — point every write alias at a version, atomically
  copy            — copy each source index into its write index
  compare         — fail if any write index has fewer docs than its source index
  check-migrated  — count docs not yet rebuilt by the ETL for a version's major
  delete-indexes  — delete a version's indexes and/or named legacy indexes
"""
from typing import Annotated, List, Optional

import typer

from digtk.commands.es import app
from digtk.lib import utils
from digtk.models.digital_website import es_schema

_ERRORS = (RuntimeError, ValueError)

SchemaVersionOption = Annotated[str, typer.Option("--schema-version", "-s", help="Schema version, e.g. 1.2.0.")]
SourceVersionOption = Annotated[Optional[str], typer.Option(
    "--source-version", help="Copy/compare from every model's <model>-<version>, e.g. the previous write version.",
)]
# Legacy indexes from before schema versioning
SourceIndexOption = Annotated[Optional[List[str]], typer.Option(
    "--source-index", help="A model's source index by name, e.g. item-1796318256761; repeatable.",
)]


def _source_opts(source_version, source_index):
    """Build es_schema.sources() opts from the CLI options.

    :param str source_version: --source-version.
    :param list source_index: --source-index values.
    :returns: {source_version, source_indexes}
    :rtype: dict
    """
    return {"source_version": source_version, "source_indexes": source_index or []}


@app.command()
def state():
    """Show where every model's write alias points, then every index
    with its schema version, doc count and aliases."""
    try:
        result = es_schema.state()
        report = es_schema.state_report(result)
        for line in report:
            utils.log(line)
        utils.result({"status": "success", **result, "report": report})
    except _ERRORS as e:
        utils.error(str(e))


@app.command("create-indexes")
def create_indexes(
    schema_version: SchemaVersionOption,
    force: Annotated[bool, typer.Option("--force", help="Skip the safety checks.")] = False,
):
    """Create <model>-<version> for every model from the website's index configs in CaskFS.
    Refused, unless --force, when versions are mixed, the version isn't newer
    or the indexes already exist."""
    try:
        result = es_schema.create_indexes(schema_version, {"force": force})
        for i in result["indexes"]:
            utils.log(f"created {i['index']}")
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))


@app.command("set-alias")
def set_alias(schema_version: SchemaVersionOption):
    """Point every model's write alias at <model>-<version> in one atomic call."""
    try:
        result = es_schema.set_write_aliases(schema_version)
        for a in result["aliases"]:
            utils.log(f"{a['alias']} -> {a['index']}")
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))


@app.command()
def copy(
    source_version: SourceVersionOption = None,
    source_index: SourceIndexOption = None,
    wait: Annotated[bool, typer.Option("--wait", help="Wait for the copies to finish.")] = False,
    poll_interval: Annotated[float, typer.Option("--poll-interval", help="Seconds between polls with --wait.")] = 10.0,
):
    """Copy each model's source index into its write index with _reindex. Docs
    already in the write index are never overwritten."""
    try:
        result = es_schema.copy({
            **_source_opts(source_version, source_index),
            "wait": wait, "poll_interval": poll_interval, "on_poll": _log_copy_progress,
        })
        if wait:
            failed = [c for c in result["copies"] if c.get("error")]
            if failed:
                utils.error("; ".join(f"{c['source']} -> {c['dest']}: {c['error']}" for c in failed))
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))


def _log_copy_progress(task):
    """Log a copy task's progress.

    :param dict task: Elasticsearch task body.
    """
    status = (task.get("task") or {}).get("status") or {}
    desc = (task.get("task") or {}).get("description", "copy")
    total = f"/{status['total']}" if status.get("total") else ""
    utils.log(f"{desc}: {status.get('created', 0)}{total} created")


@app.command()
def compare(source_version: SourceVersionOption = None, source_index: SourceIndexOption = None):
    """Compare doc counts; fails if any write index has fewer docs than its source index."""
    try:
        result = es_schema.compare(_source_opts(source_version, source_index))
        lines = [f"{c['source']}: {c['sourceCount']}, {c['dest']}: {c['destCount']}" for c in result["counts"]]
        if not result["ok"]:
            utils.error("write indexes have fewer docs: " + "; ".join(lines))
        for line in lines:
            utils.log(line)
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))


@app.command("check-migrated")
def check_migrated(
    schema_version: SchemaVersionOption,
    fail: Annotated[bool, typer.Option("--fail", help="Exit with an error if any doc is stale.")] = False,
):
    """Count each model's docs whose schemaMajor stamp isn't the version's major,
    e.g. copies still waiting for gold_dcs_reindex_collection after a major bump."""
    try:
        result = es_schema.check_migrated(schema_version)
        for m in result["models"]:
            utils.log(f"{m['index']}: {m['stale']} of {m['total']} docs stale")
        for model in result["skipped"]:
            utils.log(f"{model}: skipped, its index doesn't map schemaMajor")
        if result["missing"]:
            utils.log(f"missing: {', '.join(result['missing'])}")
        if fail and not result["ok"]:
            utils.error(f"schema {schema_version} has stale docs or missing indexes; reindex every collection")
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))


@app.command("delete-indexes")
def delete_indexes(
    schema_version: Annotated[Optional[str], typer.Option(
        "--schema-version", "-s", help="Delete every model's index for this version.",
    )] = None,
    # Legacy indexes from before schema versioning
    index: Annotated[Optional[List[str]], typer.Option(
        "--index", help="A legacy pre-versioning index to delete, e.g. item-1796318256761; repeatable.",
    )] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm the delete.")] = False,
):
    """Delete a schema version's indexes and/or named indexes. --index is for
    legacy <model>-<timestamp> indexes from before schema versioning, which
    --schema-version can't reach. Refused for any index an alias still points at;
    check the website's ES_SCHEMA_VERSION has moved off it first."""
    try:
        if not yes:
            raise ValueError("pass --yes to delete indexes")
        result = es_schema.delete_indexes({"schema_version": schema_version, "indexes": index or []})
        utils.log(f"deleted {', '.join(result['deleted']) or 'nothing'}")
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))
