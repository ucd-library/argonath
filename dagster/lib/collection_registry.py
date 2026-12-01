"""
Dagster's side of the collection_registry store (see digtk.models.collection_registry
and exec/digtk/sql/collection_registry.sql): the job queue, item/collection job
results and collection rollups. Every call goes through the digtk CLI (`digtk
state ...`) via lib.utils.exec(), like every other Dagster/digtk interaction.

Recording a result is best-effort: record_item_result() logs a warning and
carries on if digtk or the database fails, so a missing schema or unreachable
Postgres never fails an item run. Everything else (enqueue, pending, ack,
rollups) raises, so sensor ticks and collection ops show the error.
"""
import datetime
import json

import dagster as dg

from lib.utils import exec

# Queue keys, not current Dagster job names.
ITEM_JOB = "process_item_job"  # gold_dcs_process_item's queue
ROLLUP_JOB = "collection_rollup_job"  # gold_dcs_collection_rollup's results

# Run tag set whenever an item result is recorded, so process_item_failure
# can tell which failed runs already have one.
RESULT_TAG = "argonath/result"


def _state(args):
    """Run a `digtk state` subcommand and return its result.

    :param list[str] args: Subcommand and arguments, e.g. ["rollups-due"].
    :returns: digtk's parsed JSON result.
    :rtype: dict
    :raises RuntimeError: If the command reports an error.
    """
    result = exec(["digtk", "state"] + args, {"check": False})
    if result.get("status") != "success":
        raise RuntimeError(f"digtk state {args[0]} failed: {result.get('error') or result}")
    return result


def item_result(context, item, status, opts={}):
    """Build an item job result for record_item_result().

    :param context: Dagster op or sensor context (for the run id).
    :param dict item: The item job's item dict ({"item", ...}, plus "ark" once
        pdc_generate_item_record has built the record).
    :param str status: "success" or "failed".
    :param dict opts: 'error' (str), 'run_id' (defaults to context.run_id).
    :returns: {"status", "run_id", "ark", "error", "finished_at"}.
    :rtype: dict
    """
    return {
        "status": status,
        "run_id": opts.get("run_id") or context.run_id,
        "ark": item.get("ark"),
        "error": opts.get("error"),
        "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def record_item_result(item, result, opts={}):
    """Record an item job's result in collection_registry. Never raises.

    :param str item: Item bronze folder path.
    :param dict result: item_result()'s dict.
    :param dict opts: 'log' (logger, default dagster's), 'context' (op context —
        when given, the run is tagged RESULT_TAG=<status>).
    :returns: True if the result was recorded.
    :rtype: bool
    """
    log = opts.get("log") or dg.get_dagster_logger()
    cmd = ["result", "--job-name", ITEM_JOB, "--item", item, "--result", json.dumps(result)]
    if result.get("ark"):
        cmd += ["--ark", result["ark"]]
    context = opts.get("context")
    if context is not None:
        context.instance.add_run_tags(context.run_id, {RESULT_TAG: result["status"]})
    try:
        _state(cmd)
    except Exception as e:
        log.warning(f"collection_registry: couldn't record {result['status']} for {item}: {e}")
        return False
    return True


def enqueue_collection(key, opts={}):
    """Queue item runs for a collection (`digtk state enqueue-collection`).

    :param str key: Collection key, e.g. "bronze/preservica/haeger".
    :param dict opts: 'batch' (str, e.g. the launching run id), 'force'
        (bool, queue rows that regenerate existing derivatives).
    :returns: {"collection", "items", "added", "removed", "enqueued"}.
    :rtype: dict
    """
    args = ["enqueue-collection", "--collection-key", key]
    if opts.get("batch"):
        args += ["--batch", opts["batch"]]
    if opts.get("force"):
        args.append("--force")
    return _state(args)


def enqueue_items(paths, opts={}):
    """Queue item runs for specific item folders (`digtk state enqueue-items`).

    :param list[str] paths: Bronze item folders.
    :param dict opts: 'trigger' (str), 'batch' (str).
    :returns: {"items", "enqueued", "collections"}.
    :rtype: dict
    """
    args = ["enqueue-items"]
    for path in paths:
        args += ["--item", path]
    if opts.get("trigger"):
        args += ["--trigger", opts["trigger"]]
    if opts.get("batch"):
        args += ["--batch", opts["batch"]]
    return _state(args)


def cask_changes(cursor, opts={}):
    """Bronze item changes from the CaskFS audit log (`digtk state cask-changes`).

    :param dict|None cursor: The previous result's cursor; None starts at the newest event.
    :param dict opts: 'hold' (collection keys mid-import, their changes wait).
    :returns: {"process", "reindex", "delete", "cleanup", "collections", "removed", "skipped", "held", "cursor"}.
    :rtype: dict
    """
    args = ["cask-changes"]
    if cursor is not None:
        args += ["--cursor", json.dumps(cursor)]
    for key in opts.get("hold") or []:
        args += ["--hold", key]
    return _state(args)


def pending(job_name, limit):
    """The oldest queued rows for a job, without removing them.

    :param str job_name: e.g. ITEM_JOB.
    :param int limit: Most rows to return.
    :returns: [{"id", "config", "item", "collection", ...}].
    :rtype: list[dict]
    """
    return _state(["pending", "--job-name", job_name, "--limit", str(limit)])["rows"]


def ack(ids):
    """Remove queued rows whose runs were submitted.

    :param list[int] ids: job_queue ids.
    :returns: How many rows were removed.
    :rtype: int
    """
    if not ids:
        return 0
    args = ["ack"]
    for i in ids:
        args += ["--id", str(i)]
    return _state(args)["removed"]


def rollups_due():
    """Collections whose items finished since their last rollup.

    :returns: [{"collection", "latest_result_at"}].
    :rtype: list[dict]
    """
    return _state(["rollups-due"])["collections"]


def rollup(key):
    """Recompute and record a collection's rollup.

    :param str key: Collection key.
    :returns: {"collection", "item_count", "succeeded", "failed", "never_run", "failed_items", "rolled_up_at"}.
    :rtype: dict
    """
    return _state(["rollup", "--collection-key", key])
