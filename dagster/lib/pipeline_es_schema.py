"""
Showcase Elasticsearch schema jobs: create a new schema version's write indexes
for every model, move the read aliases to it, move the write aliases back,
list index state, and delete old indexes.

Every showcase ES model shares one schema version, chosen in the job config;
indexes are named <model>-<version>. The website reads <model>-read and digtk
writes <model>-write. Each op runs `digtk showcase es-schema` through
lib.utils.exec(), which talks to Elasticsearch directly. Mappings come from the
website's <model> index templates, so deploy it with the new mappings first.

While es_schema_create_write_index or es_schema_update_write_index runs, or
after the former failed with the write aliases moved, es_writes_paused() makes the sensors that write ES skip
(item_queue, gold_dcs_collection_rollup_trigger, bronze_collection_cask_audit).
Their work waits in the job queue and the CaskFS audit log until it clears.
"""
import time

import dagster as dg
from dagster import OpExecutionContext, job, op

from lib.configs import (
    EsDeleteIndexesConfig, EsSchemaCreateWriteIndexConfig, EsSchemaUpdateReadIndexConfig, EsSchemaUpdateWriteIndexConfig,
)
from lib.utils import IN_FLIGHT_STATUSES, default_run_config, exec

CREATE_WRITE_INDEX_JOB = "es_schema_create_write_index"
UPDATE_WRITE_INDEX_JOB = "es_schema_update_write_index"

# Jobs that move write aliases; ES writes pause while they run.
WRITE_ALIAS_JOBS = [CREATE_WRITE_INDEX_JOB, UPDATE_WRITE_INDEX_JOB]

# argonath/kind tags of runs that write the showcase ES indexes.
ES_WRITER_KINDS = [
    "item", "cask-changes", "collection-rollup", "collection-reindex",
    "collection-delete", "collection-unpublish", "item-delete",
]

_ENDED_BADLY = [dg.DagsterRunStatus.FAILURE, dg.DagsterRunStatus.CANCELED]


def es_writes_paused(instance, opts={}):
    """Why sensors that write ES should skip this tick, or None.

    Paused while an es_schema_create_write_index or es_schema_update_write_index
    run is queued or running, and after the latest create run failed or was
    canceled while any read and write alias still differ. Re-executing it, or
    pointing write back, clears the pause.

    :param instance: Dagster instance.
    :param dict opts: 'state' (callable returning `es-schema state` output, for tests).
    :returns: A skip reason, or None when writes may go ahead.
    :rtype: str|None
    """
    for job_name in WRITE_ALIAS_JOBS:
        running = instance.get_runs(dg.RunsFilter(job_name=job_name, statuses=IN_FLIGHT_STATUSES), limit=1)
        if running:
            return f"ES writes paused: {job_name} run {running[0].run_id[:8]} is in progress"

    latest = instance.get_runs(dg.RunsFilter(job_name=CREATE_WRITE_INDEX_JOB), limit=1)
    if not latest or latest[0].status not in _ENDED_BADLY:
        return None

    state = (opts.get("state") or _es_schema_state)()
    split = split_aliases(state.get("aliases", {}))
    if not split:
        return None
    return (
        f"ES writes paused: {CREATE_WRITE_INDEX_JOB} run {latest[0].run_id[:8]} ended "
        f"{latest[0].status.value.lower()} with read and write split for {', '.join(split)}; "
        f"re-execute it from failure, or point write back with {UPDATE_WRITE_INDEX_JOB}"
    )


def _es_schema_state():
    """Current alias state from `digtk showcase es-schema state`.

    :returns: The command's result.
    :rtype: dict
    """
    return exec(["digtk", "showcase", "es-schema", "state"])


def split_aliases(aliases):
    """Models whose read and write aliases point at different indexes.

    :param dict aliases: {alias: [index]}, as in `es-schema state`.
    :returns: Sorted model names.
    :rtype: list
    """
    models = {a[:-len("-read")] for a in aliases if a.endswith("-read")}
    return sorted(m for m in models if sorted(aliases.get(f"{m}-read", [])) != sorted(aliases.get(f"{m}-write", [])))


def in_flight_writers(instance):
    """Queued or running runs that write ES.

    :param instance: Dagster instance.
    :returns: [(kind, run_id)]
    :rtype: list
    """
    out = []
    for kind in ES_WRITER_KINDS:
        runs = instance.get_runs(dg.RunsFilter(tags={"argonath/kind": kind}, statuses=IN_FLIGHT_STATUSES))
        out += [(kind, r.run_id) for r in runs]
    return out


def wait_for_writers(context, opts={}):
    """Wait until no ES writer runs are queued or running.

    The sensors already skip while the calling job runs, so the count only falls.

    :param context: Dagster op execution context.
    :param dict opts: 'timeout' and 'poll_interval' (seconds), 'sleep' and 'clock' (for tests).
    :raises dg.Failure: If writers are still running at the timeout.
    """
    sleep = opts.get("sleep", time.sleep)
    clock = opts.get("clock", time.monotonic)
    deadline = clock() + opts.get("timeout", 3600)
    while True:
        writers = in_flight_writers(context.instance)
        if not writers:
            context.log.info("no ES writer runs in flight")
            return
        counts = {}
        for kind, _ in writers:
            counts[kind] = counts.get(kind, 0) + 1
        summary = ", ".join(f"{k} x{n}" for k, n in sorted(counts.items()))
        if clock() >= deadline:
            ids = ", ".join(run_id[:8] for _, run_id in writers)
            raise dg.Failure(f"ES writer runs still in flight after {opts.get('timeout', 3600)}s ({summary}): {ids}")
        context.log.info(f"waiting for {len(writers)} ES writer run(s): {summary}")
        sleep(opts.get("poll_interval", 10))


@op
def es_schema_create_indexes(context: OpExecutionContext, config: EsSchemaCreateWriteIndexConfig) -> dict:
    """Wait for in-flight ES writer runs, then create <model>-<version> for
    every model (`digtk showcase es-schema create-indexes`).

    :param context: Dagster op execution context.
    :param config: EsSchemaCreateWriteIndexConfig.
    :returns: {version, poll_interval} for the following ops.
    :rtype: dict
    :raises ValueError: If no schema_version was given.
    """
    if not config.schema_version:
        raise ValueError("schema_version is required, e.g. 2.0.0")
    wait_for_writers(context, {"timeout": config.wait_timeout, "poll_interval": config.poll_interval})
    cmd = ["digtk", "showcase", "es-schema", "create-indexes", "--schema-version", config.schema_version]
    if config.force:
        cmd.append("--force")
    result = exec(cmd)
    for i in result["indexes"]:
        context.log.info(f"created {i['index']} (write index was {i['previousWriteIndex']})")
    return {"version": result["version"], "poll_interval": config.poll_interval}


@op
def es_schema_set_write_aliases(context: OpExecutionContext, target: dict) -> dict:
    """Switch every <model>-write to the new version in one atomic call,
    so digtk writes land in the new indexes.

    :param context: Dagster op execution context.
    :param dict target: es_schema_create_indexes output.
    :returns: target, unchanged.
    :rtype: dict
    """
    result = exec(["digtk", "showcase", "es-schema", "set-alias", "write", "--schema-version", target["version"]])
    for a in result["aliases"]:
        context.log.info(f"{a['alias']} -> {a['index']} (was {', '.join(a['previous']) or 'unset'})")
    return target


@op
def es_schema_copy(context: OpExecutionContext, target: dict) -> dict:
    """Copy each model's read index into its new write index (`digtk showcase es-schema copy --wait`).
    Docs digtk wrote since the alias switch are kept.

    :param context: Dagster op execution context.
    :param dict target: es_schema_set_write_aliases output.
    :returns: target, unchanged.
    :rtype: dict
    """
    result = exec(["digtk", "showcase", "es-schema", "copy", "--wait", "--poll-interval", str(target["poll_interval"])])
    for c in result["copies"]:
        context.log.info(
            f"copied {c['source']} -> {c['dest']}: {c.get('created', 0)} created, "
            f"{c.get('versionConflicts', 0)} already newer in dest"
        )
    return target


@op
def es_schema_compare(context: OpExecutionContext, target: dict):
    """Check every new index has at least as many docs as the old one.

    :param context: Dagster op execution context.
    :param dict target: es_schema_copy output.
    """
    result = exec(["digtk", "showcase", "es-schema", "compare"])
    for c in result["counts"]:
        context.log.info(f"{c['source']}: {c['sourceCount']} docs, {c['dest']}: {c['destCount']} docs")
    context.log.info(f"Check the new indexes, then run es_schema_update_read_index with schema_version {target['version']}.")


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_schema_create_indexes": EsSchemaCreateWriteIndexConfig}),
)
def es_schema_create_write_index():
    """Create a new index for every showcase model, point each write alias at it, and copy the data from the previous write indexes in. 
    The read alias will still point at the previous read indexes until es_schema_update_read_index is run.
    Note: runs triggered from sensors are paused until this finishes, but ensure that manual imports aren't run during this job.
    Important: schema changes should be deployed to the showcase app before running this job, so the new mappings are in place for the new indexes.
    If there are new fields in the schema, you may need to run the gold_dcs_reindex_collection job for all partitions to build that data.
    """
    es_schema_compare(es_schema_copy(es_schema_set_write_aliases(es_schema_create_indexes())))


@op
def es_schema_set_read_aliases(context: OpExecutionContext, config: EsSchemaUpdateReadIndexConfig):
    """Switch every <model>-read to the given version in one atomic call.

    :param context: Dagster op execution context.
    :param config: EsSchemaUpdateReadIndexConfig.
    :raises ValueError: If no schema_version was given.
    """
    if not config.schema_version:
        raise ValueError("schema_version is required")

    state = exec(["digtk", "showcase", "es-schema", "state"])
    behind = [
        alias for alias, targets in state.get("aliases", {}).items()
        if alias.endswith("-write") and targets != [f"{alias[:-len('-write')]}-{config.schema_version}"]
    ]
    if behind:
        context.log.warning(f"{', '.join(behind)} aren't on {config.schema_version}; digtk writes won't reach the indexes being read")

    result = exec(["digtk", "showcase", "es-schema", "set-alias", "read", "--schema-version", config.schema_version])
    for a in result["aliases"]:
        context.log.info(f"{a['alias']} -> {a['index']} (was {', '.join(a['previous']) or 'unset'})")
    context.log.info("Delete the old indexes with es_schema_delete_indexes once you're happy.")


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_schema_set_read_aliases": EsSchemaUpdateReadIndexConfig}),
)
def es_schema_update_read_index():
    """Point every showcase model's read alias at a schema version, so the site starts serving it. Run after es_schema_create_write_index
    and checking the new indexes. Undo by running it with the previous schema version.
    """
    es_schema_set_read_aliases()


@op
def es_schema_revert_write_aliases(context: OpExecutionContext, config: EsSchemaUpdateWriteIndexConfig):
    """Wait for in-flight ES writer runs, then switch every <model>-write to
    the given version in one atomic call.

    :param context: Dagster op execution context.
    :param config: EsSchemaUpdateWriteIndexConfig.
    :raises ValueError: If no schema_version was given.
    """
    if not config.schema_version:
        raise ValueError("schema_version is required")
    wait_for_writers(context, {"timeout": config.wait_timeout, "poll_interval": config.poll_interval})

    state = exec(["digtk", "showcase", "es-schema", "state"])
    split = [
        alias for alias, targets in state.get("aliases", {}).items()
        if alias.endswith("-read") and targets != [f"{alias[:-len('-read')]}-{config.schema_version}"]
    ]
    if split:
        context.log.warning(f"{', '.join(split)} aren't on {config.schema_version}; digtk writes won't reach the indexes being read")

    result = exec(["digtk", "showcase", "es-schema", "set-alias", "write", "--schema-version", config.schema_version])
    for a in result["aliases"]:
        context.log.info(f"{a['alias']} -> {a['index']} (was {', '.join(a['previous']) or 'unset'})")
    context.log.info(
        "Reindex anything ingested since the last write alias change. "
        "Delete the unaliased indexes with es_schema_delete_indexes, or use force to recreate them."
    )


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_schema_revert_write_aliases": EsSchemaUpdateWriteIndexConfig}),
)
def es_schema_update_write_index():
    """Point every showcase model's write alias at a schema version, so the site starts writing to it. This reverts a previous write alias change from the es_schema_create_write_index job.
    Note: if collections/items have been ingested between these runs, they will need to be reindexed.
    """
    es_schema_revert_write_aliases()


@op
def es_schema_log_state(context: OpExecutionContext):
    """Log where every model's read/write alias points, then every index with
    its version, doc count and aliases (`digtk showcase es-schema state`).

    :param context: Dagster op execution context.
    """
    state = exec(["digtk", "showcase", "es-schema", "state"])
    context.log.info("\n".join(state["report"]))


@job(tags={"argonath/kind": "es-schema"})
def es_schema_state():
    """List all read/write aliases and which indexes they point to, and list
    every index with its schema version, document count, and health."""
    es_schema_log_state()


@op
def es_schema_delete_index_set(context: OpExecutionContext, config: EsDeleteIndexesConfig):
    """Delete a schema version's indexes and/or individual indexes. digtk
    refuses anything an alias still points at.

    :param context: Dagster op execution context.
    :param config: EsDeleteIndexesConfig.
    :raises ValueError: If neither schema_version nor indexes was given.
    """
    if not config.schema_version and not config.indexes:
        raise ValueError("schema_version or indexes is required")
    cmd = ["digtk", "showcase", "es-schema", "delete-indexes", "--yes"]
    if config.schema_version:
        cmd += ["--schema-version", config.schema_version]
    for index in config.indexes:
        cmd += ["--index", index]
    result = exec(cmd)
    context.log.info(f"deleted {', '.join(result['deleted']) or 'nothing'}")
    if result.get("missing"):
        context.log.info(f"not found: {', '.join(result['missing'])}")


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_schema_delete_index_set": EsDeleteIndexesConfig}),
)
def es_schema_delete_indexes():
    """Delete old schema version's showcase indexes. This should be ran after es_schema_update_read_index. 
    If trying to delete a schema version that still has aliases pointing to it, the command will fail.
    """
    es_schema_delete_index_set()
