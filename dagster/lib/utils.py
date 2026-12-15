"""
Shared utilities: database connection, subprocess exec() helper, and manifest writer.

The exec() helper runs digtk CLI commands, streams output to Dagster logs,
and returns the last stdout line parsed as JSON — matching the aggie-experts pattern.
"""
import os
import sys
import json
import datetime
import subprocess
import signal
import atexit

import dagster as dg
import psycopg2
import yaml
from dagster_celery import celery_executor


# ---------------------------------------------------------------------------
# Database connection
# ---------------------------------------------------------------------------

conn = psycopg2.connect(
    host=os.getenv("DAGSTER_POSTGRES_HOST", "localhost"),
    database=os.getenv("DAGSTER_POSTGRES_DB", "dagster"),
    user=os.getenv("DAGSTER_POSTGRES_USER", "postgres"),
    password=os.getenv("DAGSTER_POSTGRES_PASSWORD", "postgres"),
)


# Run statuses that count as queued or running.
IN_FLIGHT_STATUSES = [
    dg.DagsterRunStatus.QUEUED,
    dg.DagsterRunStatus.NOT_STARTED,
    dg.DagsterRunStatus.STARTING,
    dg.DagsterRunStatus.STARTED,
]


# ---------------------------------------------------------------------------
# Subprocess helper
# ---------------------------------------------------------------------------

class DigtkCommandError(subprocess.CalledProcessError):
    """A failed digtk command, carrying digtk's own error message.

    Still a CalledProcessError, so existing handlers keep working; str() now
    ends with digtk's reason (e.g. 'whisper command timed out') instead of
    only the exit status.

    :param int returncode: The command's exit status.
    :param list cmd: The command that ran.
    :param str|None error: digtk's 'error' message, if its last line had one.
    :param str output: The command's last output line.
    """

    def __init__(self, returncode, cmd, error=None, output=None):
        super().__init__(returncode, cmd, output=output)
        self.error = error

    def __str__(self):
        base = super().__str__()
        return f"{base} {self.error}" if self.error else base


def sensor_interval(default):
    """A sensor's minimum interval, from ARGONATH_SENSOR_INTERVAL_SECONDS when set
    (test stacks shorten it), else the sensor's own default.

    :param int default: The sensor's normal interval in seconds.
    :returns: Interval in seconds.
    :rtype: int
    """
    raw = os.environ.get("ARGONATH_SENSOR_INTERVAL_SECONDS")
    return int(raw) if raw else default


def sensor_default_status():
    """Sensor status on a fresh Dagster instance. Running unless
    ARGONATH_SENSORS_DEFAULT_RUNNING is false. Only applies to sensors
    with no saved state; a UI toggle always wins.

    :returns: Dagster default sensor status.
    :rtype: dg.DefaultSensorStatus
    """
    raw = os.environ.get("ARGONATH_SENSORS_DEFAULT_RUNNING", "")
    if raw.strip().lower() in ("0", "false", "no", "off"):
        return dg.DefaultSensorStatus.STOPPED
    return dg.DefaultSensorStatus.RUNNING


def _digtk_error(last_line):
    """Pull digtk's 'error' message out of its last output line.

    :param str last_line: The command's last stdout line.
    :returns: The error message, or None if the line isn't digtk error JSON.
    :rtype: str|None
    """
    try:
        data = json.loads(last_line)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"]).strip()
    return None


def exec(cmd, opts={}):
    """Run a digtk CLI command, stream output to stdout, and return the last line as JSON.

    The digtk CLI's default --output mode ('auto') already prints its final JSON
    result line whenever stdout isn't a terminal — true here regardless, since
    subprocess.Popen's stdout=PIPE below is never a tty — but `--output json` is
    inserted explicitly anyway so this bridge never silently depends on that
    auto-detection (see digtk.lib.utils's module docstring). This function
    captures the whole stream so all output appears in Dagster's run logs, then
    returns the parsed JSON result.

    :param list cmd: Command and arguments (e.g. ['digtk', 'ingest', 'file', path]).
    :param dict opts: Options: check (bool, default True), no_json_parse (bool).
    :returns: Parsed JSON result dict, or the raw last line string if no_json_parse=True.
    :rtype: dict | str
    :raises DigtkCommandError: (a subprocess.CalledProcessError) If the command
        exits non-zero and check=True; its message includes digtk's error.
    """
    check = opts.get("check", True)
    no_json_parse = opts.get("no_json_parse", False)

    cmd = [cmd[0], "--output", "json"] + list(cmd[1:])
    print(f"Executing: {' '.join(cmd)}")

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )

    def _terminate():
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except Exception:
                try:
                    process.terminate()
                except Exception:
                    pass

    atexit.register(_terminate)

    try:
        last_line = ""
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            last_line = line

        rc = process.wait()
        if check and rc != 0:
            raise DigtkCommandError(rc, cmd, error=_digtk_error(last_line), output=last_line.strip())

        if no_json_parse:
            return last_line.strip()

        try:
            return json.loads(last_line)
        except json.JSONDecodeError:
            return {"error": "failed to parse last stdout line as JSON", "raw": last_line.strip()}
    finally:
        atexit.unregister(_terminate)
        if process.stdout:
            process.stdout.close()


# ---------------------------------------------------------------------------
# Celery run config
# ---------------------------------------------------------------------------

def load_celery_run_config():
    """Load celery_config.yaml (the celery executor's `execution:` block).

    :returns: Parsed run config dict.
    :rtype: dict
    """
    path = os.path.join(os.path.dirname(__file__), "..", "celery_config.yaml")
    with open(path) as f:
        return yaml.safe_load(f)


# Celery queues (worker pools). Every op runs on COMPUTE_QUEUE (celery_config.yaml's
# task_default_queue) unless tagged with LLM_OP_TAGS.
COMPUTE_QUEUE = "compute-worker"
# Ops whose digtk command can call the Samwise LLM (digtk.lib.ai). This pool is
# sized by the llm-worker deployment's replica count (one task per worker).
LLM_QUEUE = "llm-worker"
# Op tags that route an op onto LLM_QUEUE: `@op(tags=LLM_OP_TAGS)`.
LLM_OP_TAGS = {"dagster-celery/queue": LLM_QUEUE}


_celery_executor = None


def celery_job_executor():
    """The celery executor with this deployment's broker settings built in.

    Partitioned jobs don't apply their default run config to API or sensor
    launches, so unconfigured celery would fall back to a localhost broker.
    defs.py sets it as the default executor for every job, so all ops run on
    a celery worker pool (COMPUTE_QUEUE, or LLM_QUEUE for LLM_OP_TAGS ops).

    :returns: Configured executor definition.
    :rtype: dagster.ExecutorDefinition
    """
    global _celery_executor
    if _celery_executor is None:
        _celery_executor = celery_executor.configured(
            load_celery_run_config()["execution"]["config"], name="argonath_celery")
    return _celery_executor


def default_run_config(op_configs):
    """A job's default run config: each listed op's config with its Config class defaults.

    The launchpad then shows every option, and a backfill (which never sees
    launchpad edits) runs with the same values. Broker settings live in
    celery_job_executor(), not here.

    :param dict op_configs: {op name: dagster Config class}.
    :returns: Run config dict.
    :rtype: dict
    """
    config = {}
    config["ops"] = {
        op_name: {"config": {field: getattr(cls(), field) for field in cls.model_fields}}
        for op_name, cls in op_configs.items()
    }
    return config


# ---------------------------------------------------------------------------
# Manifest writer
# ---------------------------------------------------------------------------

def write_manifest(path, data, opts={}):
    """Write a manifest.json to a process directory in CaskFS.

    Manifests record run metadata (commands, params, timestamps, outputs)
    that persists beyond Dagster's run retention window.

    :param str path: CaskFS path for the manifest.json file.
    :param dict data: Manifest payload.
    :param dict opts: Additional options passed to the CaskFS adapter.
    """
    manifest = {
        "written_at": datetime.datetime.utcnow().isoformat() + "Z",
        **data,
    }
    # CaskFS write implementation added in phase 0.2
    raise NotImplementedError("phase 0.2")
