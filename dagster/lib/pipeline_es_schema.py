"""
Showcase Elasticsearch schema jobs: create a new schema version's indexes for
every model and move the write aliases to it, move the write aliases back,
list index state, and delete old indexes.

Every showcase ES model shares one schema version, chosen in the job config;
indexes are named <model>-<version>. digtk writes <model>-write. The website
reads <model>-<ES_SCHEMA_VERSION>, so it switches versions by changing that env.
Each op runs `digtk showcase es` through lib.utils.exec(), which talks to
Elasticsearch directly. Settings and mappings come from the website's index
configs in cask:/gold/<project>/elasticsearch/<version>/, which its init writes.

While es_migrate_2_create_write_index or es_migrate_4_update_write_index runs, or
after the former failed with the write aliases moved, es_writes_paused() makes the sensors that write ES skip
(item_queue, gold_dcs_collection_rollup_trigger, bronze_collection_cask_audit).
Their work waits in the job queue and the CaskFS audit log until it clears.
"""
import time

import dagster as dg
from dagster import OpExecutionContext, job, op

from lib.configs import (
    EsDeleteIndexesConfig, EsSchemaCreateWriteIndexConfig, EsSchemaCheckMigratedConfig, EsSchemaUpdateWriteIndexConfig,
)
from lib.utils import IN_FLIGHT_STATUSES, default_run_config, exec

CREATE_WRITE_INDEX_JOB = "es_migrate_2_create_write_index"
UPDATE_WRITE_INDEX_JOB = "es_migrate_4_update_write_index"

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

    Paused while an es_migrate_2_create_write_index or es_migrate_4_update_write_index
    run is queued or running, and after the latest create run failed or was
    canceled once it had moved any write alias to its version. Re-executing it,
    or pointing write back, clears the pause.

    :param instance: Dagster instance.
    :param dict opts: 'state' (callable returning `es state` output, for tests).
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

    version = run_schema_version(latest[0])
    if not version:
        return None
    state = (opts.get("state") or _es_schema_state)()
    moved = writes_on_version(state.get("aliases", {}), version)
    if not moved:
        return None
    return (
        f"ES writes paused: {CREATE_WRITE_INDEX_JOB} run {latest[0].run_id[:8]} ended "
        f"{latest[0].status.value.lower()} after moving {', '.join(moved)} to {version}; "
        f"re-execute it from failure, or point write back with {UPDATE_WRITE_INDEX_JOB}"
    )


def run_schema_version(run):
    """The schema_version an es_migrate_2_create_write_index run was launched with.

    :param run: DagsterRun.
    :returns: The version, or None if the run config has none.
    :rtype: str|None
    """
    ops = (run.run_config or {}).get("ops") or {}
    return ((ops.get("es_migrate_2_create_indexes") or {}).get("config") or {}).get("schema_version") or None


def _es_schema_state():
    """Current alias state from `digtk showcase es state`.

    :returns: The command's result.
    :rtype: dict
    """
    return exec(["digtk", "showcase", "es", "state"])


def writes_on_version(aliases, version):
    """Models whose write alias points at <model>-<version>.

    :param dict aliases: {alias: [index]}, as in `es state`.
    :param str version: Schema version.
    :returns: Sorted model names.
    :rtype: list
    """
    models = {a[:-len("-write")] for a in aliases if a.endswith("-write")}
    return sorted(m for m in models if aliases.get(f"{m}-write") == [f"{m}-{version}"])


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
def es_migrate_2_create_indexes(context: OpExecutionContext, config: EsSchemaCreateWriteIndexConfig) -> dict:
    """Wait for in-flight ES writer runs, then create <model>-<version> for
    every model (`digtk showcase es create-indexes`).

    :param context: Dagster op execution context.
    :param config: EsSchemaCreateWriteIndexConfig.
    :returns: {version, poll_interval, sources} for the following ops; sources are the previous write indexes.
    :rtype: dict
    :raises ValueError: If no schema_version was given.
    """
    if not config.schema_version:
        raise ValueError("schema_version is required, e.g. 2.0.0")
    wait_for_writers(context, {"timeout": config.wait_timeout, "poll_interval": config.poll_interval})
    cmd = ["digtk", "showcase", "es", "create-indexes", "--schema-version", config.schema_version]
    if config.force:
        cmd.append("--force")
    result = exec(cmd)
    for i in result["indexes"]:
        context.log.info(f"created {i['index']} (write index was {i['previousWriteIndex']})")
    return {
        "version": result["version"],
        "poll_interval": config.poll_interval,
        "sources": [i["previousWriteIndex"] for i in result["indexes"]],
    }


def _source_args(target):
    """--source-index args for copy/compare, from es_migrate_2_create_indexes output.

    :param dict target: es_migrate_2_create_indexes output.
    :returns: CLI args.
    :rtype: list
    """
    args = []
    for index in target["sources"]:
        args += ["--source-index", index]
    return args


@op
def es_migrate_2_set_write_aliases(context: OpExecutionContext, target: dict) -> dict:
    """Switch every <model>-write to the new version in one atomic call,
    so digtk writes land in the new indexes.

    :param context: Dagster op execution context.
    :param dict target: es_migrate_2_create_indexes output.
    :returns: target, unchanged.
    :rtype: dict
    """
    result = exec(["digtk", "showcase", "es", "set-alias", "--schema-version", target["version"]])
    for a in result["aliases"]:
        context.log.info(f"{a['alias']} -> {a['index']} (was {', '.join(a['previous']) or 'unset'})")
    return target


@op
def es_migrate_2_copy(context: OpExecutionContext, target: dict) -> dict:
    """Copy each model's previous write index into its new one (`digtk showcase es copy --wait`).
    Docs digtk wrote since the alias switch are kept.

    :param context: Dagster op execution context.
    :param dict target: es_migrate_2_set_write_aliases output.
    :returns: target, unchanged.
    :rtype: dict
    """
    result = exec([
        "digtk", "showcase", "es", "copy", *_source_args(target),
        "--wait", "--poll-interval", str(target["poll_interval"]),
    ])
    for c in result["copies"]:
        context.log.info(
            f"copied {c['source']} -> {c['dest']}: {c.get('created', 0)} created, "
            f"{c.get('versionConflicts', 0)} already newer in dest"
        )
    return target


@op
def es_migrate_2_compare(context: OpExecutionContext, target: dict):
    """Check every new index has at least as many docs as the old one.

    :param context: Dagster op execution context.
    :param dict target: es_migrate_2_copy output.
    """
    result = exec(["digtk", "showcase", "es", "compare", *_source_args(target)])
    for c in result["counts"]:
        context.log.info(f"{c['source']}: {c['sourceCount']} docs, {c['dest']}: {c['destCount']} docs")
    if not target["version"].endswith(".0.0"):
        context.log.info(
            f"Check the new indexes, then set the showcase client's ES_SCHEMA_VERSION to {target['version']} and redeploy it."
        )
        return
    context.log.info(
        f"{target['version']} is a major bump: the copied docs still carry the old schemaMajor. "
        "Run gold_dcs_reindex_collection for every collection, check es_migrate_3_check_migrated_docs reports 0, "
        f"then set the showcase client's ES_SCHEMA_VERSION to {target['version']} and redeploy it."
    )


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_migrate_2_create_indexes": EsSchemaCreateWriteIndexConfig}),
)
def es_migrate_2_create_write_index():
    """Create a new index for every showcase model (leveraging the schema files in gold elasticsearch/<version>/), 
    point each write alias at them, and copy the data from the previous write indexes in. 
    The site read indexes will still point at ES_SCHEMA_VERSION env until it is set to the new version.
    Note: runs triggered from sensors are paused until this finishes, but ensure that manual imports aren't run during this job.
    Important: deploy the showcase app with the new schema and models/version.txt first; its init script copies the index configs to cask.
    Major versions mean the ETL builds new fields in elasticsearch, so run gold_dcs_reindex_collection for all partitions afterwards
    and check es_migrate_3_check_migrated_docs to ensure all documents are properly migrated, or the showcase client won't start on the new version.
    """
    es_migrate_2_compare(es_migrate_2_copy(es_migrate_2_set_write_aliases(es_migrate_2_create_indexes())))


@op
def es_migrate_4_revert_write_aliases(context: OpExecutionContext, config: EsSchemaUpdateWriteIndexConfig):
    """Wait for in-flight ES writer runs, then switch every <model>-write to
    the given version in one atomic call.

    :param context: Dagster op execution context.
    :param config: EsSchemaUpdateWriteIndexConfig.
    :raises ValueError: If no schema_version was given.
    """
    if not config.schema_version:
        raise ValueError("schema_version is required")
    wait_for_writers(context, {"timeout": config.wait_timeout, "poll_interval": config.poll_interval})

    result = exec(["digtk", "showcase", "es", "set-alias", "--schema-version", config.schema_version])
    for a in result["aliases"]:
        context.log.info(f"{a['alias']} -> {a['index']} (was {', '.join(a['previous']) or 'unset'})")
    context.log.info(
        "The showcase client won't start while its ES_SCHEMA_VERSION is newer than this version. "
        "Reindex anything ingested since the last write alias change. "
        "Delete the unaliased indexes with es_migrate_5_delete_indexes, or use force to recreate them."
    )


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_migrate_4_revert_write_aliases": EsSchemaUpdateWriteIndexConfig}),
)
def es_migrate_4_update_write_index():
    """Point every showcase model's write alias at a schema version, so digtk starts writing to it. This reverts a previous write alias change from the es_migrate_2_create_write_index job.
    Note: if collections/items have been ingested between these runs, they will need to be reindexed.
    The showcase client won't start while its ES_SCHEMA_VERSION is newer than the write alias.
    """
    es_migrate_4_revert_write_aliases()


@op
def es_migrate_1_log_state(context: OpExecutionContext):
    """Log where every model's write alias points, then every index with
    its version, doc count and aliases (`digtk showcase es state`).

    :param context: Dagster op execution context.
    """
    state = exec(["digtk", "showcase", "es", "state"])
    context.log.info("\n".join(state["report"]))


@job(tags={"argonath/kind": "es-schema"})
def es_migrate_1_state():
    """List every write alias and the index it points to, and list
    every index with its schema version, document count, and health."""
    es_migrate_1_log_state()


@op
def es_migrate_3_check_migrated(context: OpExecutionContext, config: EsSchemaCheckMigratedConfig):
    """Log each model's docs not yet rebuilt for the version's major (`digtk showcase es check-migrated`).

    :param context: Dagster op execution context.
    :param config: EsSchemaCheckMigratedConfig.
    :raises ValueError: If no schema_version was given.
    :raises dg.Failure: If any doc is stale or an index is missing.
    """
    if not config.schema_version:
        raise ValueError("schema_version is required, e.g. 2.0.0")
    result = exec(["digtk", "showcase", "es", "check-migrated", "--schema-version", config.schema_version])
    for m in result["models"]:
        context.log.info(f"{m['index']}: {m['stale']} of {m['total']} docs stale")
    if result["skipped"]:
        context.log.info(f"skipped (no schemaMajor mapping): {', '.join(result['skipped'])}")
    if not result["ok"]:
        missing = f"; missing {', '.join(result['missing'])}" if result["missing"] else ""
        raise dg.Failure(
            f"schema {config.schema_version} isn't fully rebuilt{missing}; "
            "run gold_dcs_reindex_collection for the remaining collections"
        )


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_migrate_3_check_migrated": EsSchemaCheckMigratedConfig}),
)
def es_migrate_3_check_migrated_docs():
    """Count each showcase model's docs whose schemaMajor stamp isn't the schema_version's major, i.e. docs copied
    by es_migrate_2_create_write_index but not yet rebuilt by gold_dcs_reindex_collection. Fails while any remain.
    The showcase client runs the same check at startup for the version in its ES_SCHEMA_VERSION.
    """
    es_migrate_3_check_migrated()


@op
def es_migrate_5_delete_index_set(context: OpExecutionContext, config: EsDeleteIndexesConfig):
    """Delete every model's index for a schema version. digtk refuses
    anything the write alias still points at.

    :param context: Dagster op execution context.
    :param config: EsDeleteIndexesConfig.
    :raises ValueError: If no schema_version was given.
    """
    if not config.schema_version:
        raise ValueError("schema_version is required, e.g. 1.0.0")
    result = exec(["digtk", "showcase", "es", "delete-indexes", "--yes", "--schema-version", config.schema_version])
    context.log.info(f"deleted {', '.join(result['deleted']) or 'nothing'}")
    if result.get("missing"):
        context.log.info(f"not found: {', '.join(result['missing'])}")


@job(
    tags={"argonath/kind": "es-schema"},
    config=default_run_config({"es_migrate_5_delete_index_set": EsDeleteIndexesConfig}),
)
def es_migrate_5_delete_indexes():
    """Delete an old schema version's showcase indexes. Only run this once the showcase client's ES_SCHEMA_VERSION
    has moved to a newer version and been deployed: the site reads its index directly, so nothing stops deleting it.
    If trying to delete a schema version that the write aliases still point to, the command will fail.
    """
    es_migrate_5_delete_index_set()
