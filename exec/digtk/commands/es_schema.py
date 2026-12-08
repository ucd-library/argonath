"""
digtk showcase es (schema commands) — manage the showcase's versioned Elasticsearch indexes
directly against Elasticsearch (see digtk.models.digital_website.es_schema).

Every model shares one schema version, given on the command line; indexes are
named <model>-<version>. The website reads <model>-read and digtk writes
<model>-write. Mappings come from the website's <model> index templates.

Subcommands:
  state           — list indexes with versions, doc counts and aliases
  create-indexes  — create <model>-<version> for every model
  set-alias       — point every read or write alias at a version, atomically
  copy            — copy each read index into its write index
  compare         — fail if any write index has fewer docs than its read index
  delete-indexes  — delete a version's indexes and/or named legacy indexes
"""
from enum import Enum
from typing import Annotated, List, Optional

import typer

from digtk.commands.es import app
from digtk.lib import utils
from digtk.models.digital_website import es_schema

_ERRORS = (RuntimeError, ValueError)

SchemaVersionOption = Annotated[str, typer.Option("--schema-version", "-s", help="Schema version, e.g. 1.2.0.")]


class AliasType(str, Enum):
    """Which alias set-alias switches."""
    read = "read"
    write = "write"


@app.command()
def state():
    """Show where every model's read and write alias points, then every index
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
    """Create <model>-<version> for every model from the website's index templates.
    Refused, unless --force, when a migration wasn't promoted, versions are mixed,
    the version isn't newer or the indexes already exist."""
    try:
        result = es_schema.create_indexes(schema_version, {"force": force})
        for i in result["indexes"]:
            utils.log(f"created {i['index']}")
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))


@app.command("set-alias")
def set_alias(
    type: Annotated[AliasType, typer.Argument(help="Alias to switch: read or write.")],
    schema_version: SchemaVersionOption,
):
    """Point every model's read or write alias at <model>-<version> in one atomic call."""
    try:
        result = es_schema.set_aliases(type.value, schema_version)
        for a in result["aliases"]:
            utils.log(f"{a['alias']} -> {a['index']}")
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))


@app.command()
def copy(
    wait: Annotated[bool, typer.Option("--wait", help="Wait for the copies to finish.")] = False,
    poll_interval: Annotated[float, typer.Option("--poll-interval", help="Seconds between polls with --wait.")] = 10.0,
):
    """Copy each model's read index into its write index with _reindex. Docs
    already in the write index are never overwritten."""
    try:
        result = es_schema.copy({"wait": wait, "poll_interval": poll_interval, "on_poll": _log_copy_progress})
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
def compare():
    """Compare doc counts; fails if any write index has fewer docs than its read index."""
    try:
        result = es_schema.compare()
        lines = [f"{c['source']}: {c['sourceCount']}, {c['dest']}: {c['destCount']}" for c in result["counts"]]
        if not result["ok"]:
            utils.error("write indexes have fewer docs: " + "; ".join(lines))
        for line in lines:
            utils.log(line)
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
    --schema-version can't reach. Refused for any index an alias still points at."""
    try:
        if not yes:
            raise ValueError("pass --yes to delete indexes")
        result = es_schema.delete_indexes({"schema_version": schema_version, "indexes": index or []})
        utils.log(f"deleted {', '.join(result['deleted']) or 'nothing'}")
        utils.result({"status": "success", **result})
    except _ERRORS as e:
        utils.error(str(e))
