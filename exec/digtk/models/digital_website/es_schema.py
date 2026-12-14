"""
Versioned Elasticsearch indexes for the showcase website.

Every showcase ES model (CONFIG["showcase"]["es_schema_models"]) moves to a new
schema version together. Indexes are named <model>-<version>; digtk writes
<model>-write, and the website reads the <model>-<version> its ES_SCHEMA_VERSION
env names. The website owns the mappings: its init copies each model's index
config to cask:/gold/<project>/elasticsearch/<version>/<model>.json, and
create_indexes() builds the new indexes from those files.
"""
import json
import re

from digtk.lib import fs, showcase_index
from digtk.lib import showcase_es_admin as es
from digtk.lib.config import CONFIG

# Per-doc stamp digtk.lib.showcase_index writes.
STAMP_FIELD = "schemaMajor"

_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def models(opts={}):
    """The showcase ES models versioned together.

    :param dict opts: 'models' (list) overrides the configured list.
    :returns: Model names.
    :rtype: list
    """
    if opts.get("models"):
        return list(opts["models"])
    return [m.strip() for m in CONFIG["showcase"]["es_schema_models"].split(",") if m.strip()]


def parse_version(version):
    """Parse a plain x.y.z schema version.

    :param str version: e.g. '2.0.0'.
    :returns: (major, minor, patch)
    :rtype: tuple
    :raises ValueError: If it isn't x.y.z.
    """
    match = _VERSION.match(version or "")
    if not match:
        raise ValueError(f"schema version '{version}' must be x.y.z, e.g. 2.0.0")
    return tuple(int(p) for p in match.groups())


def index_name(model, version):
    """Physical index name for a model and version.

    :param str model: Model name.
    :param str version: Schema version.
    :rtype: str
    """
    return f"{model}-{version}"


def schema_dir(version, opts={}):
    """CaskFS folder holding a schema version's index configs.

    :param str version: Schema version.
    :param dict opts: 'project' (gold project, default CONFIG["showcase"]["gold_project"]).
    :returns: e.g. 'cask:/gold/digital-dev/elasticsearch/2.0.0'.
    :rtype: str
    """
    project = opts.get("project") or CONFIG["showcase"]["gold_project"]
    return f"cask:/gold/{project}/elasticsearch/{version}"


def load_index_configs(version, opts={}):
    """Read every model's index config (settings and mappings) for a version from CaskFS.

    :param str version: Schema version.
    :param dict opts: schema_dir() and models() opts.
    :returns: {model: {settings, mappings}}
    :rtype: dict
    :raises RuntimeError: If a file is missing, isn't JSON, or names another version.
    """
    folder = schema_dir(version, opts)
    configs, missing = {}, []
    for model in models(opts):
        path = f"{folder}/{model}.json"
        try:
            body = json.loads(fs.read(path))
        except FileNotFoundError:
            missing.append(path)
            continue
        except ValueError as e:
            raise RuntimeError(f"{path} isn't valid JSON: {e}") from e
        meta_version = ((body.get("mappings") or {}).get("_meta") or {}).get("version")
        if meta_version and meta_version != version:
            raise RuntimeError(f"{path} is schema {meta_version}, not {version}")
        configs[model] = body
    if missing:
        raise RuntimeError(
            f"no index config at {', '.join(missing)}; deploy the showcase website with "
            f"models/version.txt at {version} and run its init (bin/init-cask.js)"
        )
    return configs


def sources(opts={}):
    """Copy/compare source index per model, from a version and/or named indexes.

    :param dict opts: 'source_version' (str), 'source_indexes' (list, e.g. legacy
        item-1796318256761), plus models() opts.
    :returns: {model: index}
    :rtype: dict
    :raises ValueError: If nothing is given, or an index matches no model.
    """
    names = models(opts)
    out = {}
    if opts.get("source_version"):
        parse_version(opts["source_version"])
        out = {m: index_name(m, opts["source_version"]) for m in names}
    for index in opts.get("source_indexes") or []:
        matches = [m for m in names if index.startswith(f"{m}-")]
        if not matches:
            raise ValueError(f"'{index}' doesn't belong to any of {', '.join(names)}")
        out[max(matches, key=len)] = index
    if not out:
        raise ValueError("a source version or source indexes are required")
    return out


def state(opts={}):
    """Indexes and aliases belonging to the showcase models.

    Refreshes the indexes first: unsearched ones skip refreshes, so their doc counts lag.

    :param dict opts: models() and showcase_es_admin opts.
    :returns: {indexes: [...], aliases: {alias: [index]}}
    :rtype: dict
    """
    names = models(opts)
    prefixes = tuple(f"{m}-" for m in names)
    es.refresh(",".join(f"{m}-*" for m in names), opts)
    full = es.get_state(opts)
    return {
        "indexes": [i for i in full["indexes"] if i["index"].startswith(prefixes)],
        "aliases": {a: t for a, t in full["aliases"].items() if a.startswith(prefixes)},
    }


def state_report(state_result, opts={}):
    """Format state() as text: where each write alias points, then every index.

    Tolerates broken states (missing or split aliases) so it can show them.

    :param dict state_result: state() result.
    :param dict opts: models() opts.
    :returns: Report lines.
    :rtype: list
    """
    info = {i["index"]: i for i in state_result["indexes"]}

    def describe(index):
        i = info.get(index) or {}
        return f"{index} (v{i.get('version') or '?'}, {i.get('docs', '?')} docs)"

    alias_rows = []
    for model in models(opts):
        targets = state_result["aliases"].get(f"{model}-write", [])
        if not targets:
            status = "missing alias"
        elif len(targets) > 1:
            status = "split alias"
        else:
            status = ""
        alias_rows.append([model, "write ->", ", ".join(describe(t) for t in targets) or "(none)", status])

    index_rows = [["INDEX", "VERSION", "DOCS", "HEALTH", "ALIASES"]] + [
        [i["index"], i["version"] or "-", str(i["docs"]), i.get("health") or "-", ", ".join(i["aliases"]) or "(none)"]
        for i in state_result["indexes"]
    ]

    lines = ["Write aliases:"] + ["  " + line for line in _columns(alias_rows)]
    lines += ["", f"Indexes ({len(state_result['indexes'])}):"] + ["  " + line for line in _columns(index_rows)]
    return lines


def _columns(rows):
    """Left-align rows of cells into padded columns.

    :param list rows: Lists of cell strings.
    :returns: One string per row.
    :rtype: list
    """
    if not rows:
        return []
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    return ["  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip() for row in rows]


def model_states(opts={}):
    """Each model's write alias target and its version.

    :param dict opts: models() and showcase_es_admin opts.
    :returns: [{model, write, write_version}]; write is None when the alias is missing.
    :rtype: list
    :raises RuntimeError: If a write alias points at more than one index.
    """
    full = es.get_state(opts)
    versions = {i["index"]: i["version"] for i in full["indexes"]}
    out = []
    for model in models(opts):
        targets = full["aliases"].get(f"{model}-write", [])
        if len(targets) > 1:
            raise RuntimeError(f"{model}-write points at {len(targets)} indexes ({', '.join(targets)}); fix it by hand")
        write = targets[0] if targets else None
        out.append({"model": model, "write": write, "write_version": versions.get(write) if write else None})
    return out


def create_indexes(version, opts={}):
    """Create <model>-<version> for every model from the version's index configs in CaskFS.

    Refused, unless opts['force'], when current versions are mixed, the version
    isn't newer, or an index already exists. Always refused when the major is
    above showcase_index.MAX_SCHEMA_MAJOR, a config file is missing or an
    existing index has aliases.

    :param str version: New schema version, x.y.z.
    :param dict opts: 'force', plus load_index_configs(), models() and showcase_es_admin opts.
    :returns: {version, indexes: [{model, index, previousWriteIndex, recreated}]}
    :rtype: dict
    :raises RuntimeError: When refused.
    :raises ValueError: On a bad version.
    """
    major = parse_version(version)[0]
    if major > showcase_index.MAX_SCHEMA_MAJOR:
        raise RuntimeError(
            f"schema {version} is major {major}, but this digtk's ETL only builds documents for major "
            f"{showcase_index.MAX_SCHEMA_MAJOR}; deploy the argonath ETL change (MAX_SCHEMA_MAJOR) first"
        )
    states = model_states(opts)
    missing = [s["model"] for s in states if not s["write"]]
    if missing:
        raise RuntimeError(f"missing write aliases for {', '.join(missing)}; run the showcase website's init first")

    if not opts.get("force"):
        _check_can_migrate(version, states, opts)

    # read every config before creating anything
    configs = load_index_configs(version, opts)
    indexes = []
    for s in states:
        index = index_name(s["model"], version)
        recreated = False
        if es.index_exists(index, opts):
            if es.get_index_aliases(index, opts):
                raise RuntimeError(f"refusing to recreate '{index}': an alias points at it")
            es.delete_index(index, opts)
            recreated = True
        es.create_index(index, {**opts, "body": configs[s["model"]], "meta": {"version": version}})
        indexes.append({"model": s["model"], "index": index, "previousWriteIndex": s["write"], "recreated": recreated})
    return {"version": version, "indexes": indexes}


def _check_can_migrate(version, states, opts):
    """Safety checks before creating a new version's indexes.

    :param str version: New schema version.
    :param list states: model_states() result.
    :param dict opts: showcase_es_admin opts.
    :raises RuntimeError: When a check fails.
    """
    current = sorted({s["write_version"] or "unversioned" for s in states})
    if len(current) > 1:
        raise RuntimeError(f"indexes are on mixed schema versions ({', '.join(current)}); force to migrate them together")
    if current[0] != "unversioned" and _VERSION.match(current[0]) and parse_version(version) <= parse_version(current[0]):
        raise RuntimeError(f"schema {version} is not newer than the current {current[0]}; pick a higher version or force")

    existing = [index_name(s["model"], version) for s in states if es.index_exists(index_name(s["model"], version), opts)]
    if existing:
        raise RuntimeError(f"{', '.join(existing)} already exist; force to recreate them")


def set_write_aliases(version, opts={}):
    """Point every model's write alias at <model>-<version> in one atomic call.

    :param str version: Schema version.
    :param dict opts: models() and showcase_es_admin opts.
    :returns: {version, changed, aliases: [{alias, index, previous}]}
    :rtype: dict
    :raises ValueError: On a bad version.
    :raises RuntimeError: If a target index is missing.
    """
    parse_version(version)

    names = models(opts)
    missing = [index_name(m, version) for m in names if not es.index_exists(index_name(m, version), opts)]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} don't exist; run create-indexes first")

    actions = []
    aliases = []
    for model in names:
        alias = f"{model}-write"
        index = index_name(model, version)
        previous = es.get_alias_targets(alias, opts)
        aliases.append({"alias": alias, "index": index, "previous": previous})
        if previous == [index]:
            continue
        actions += [{"remove": {"index": p, "alias": alias}} for p in previous]
        actions.append({"add": {"index": index, "alias": alias}})

    if actions:
        es.update_aliases(actions, opts)
    return {"version": version, "changed": bool(actions), "aliases": aliases}


def copy(opts={}):
    """Copy each model's source index into its write index with _reindex.

    Docs already in the write index (written since the alias switch) are kept.

    :param dict opts: sources() opts, 'wait', 'poll_interval', 'on_poll', 'sleep',
        plus models() and showcase_es_admin opts.
    :returns: {completed, copies: [{model, source, dest, task, ...}]}; with wait,
        each copy also has created, versionConflicts, failures and error.
    :rtype: dict
    :raises RuntimeError: If a model's source is its write index.
    """
    source_for = sources(opts)
    states = [s for s in model_states(opts) if s["model"] in source_for]
    same = [s["model"] for s in states if source_for[s["model"]] == s["write"]]
    if same:
        raise RuntimeError(
            f"source and write are the same index for {', '.join(same)}; run create-indexes and set-alias first"
        )

    copies = [
        {"model": s["model"], "source": source_for[s["model"]], "dest": s["write"],
         "task": es.start_reindex(source_for[s["model"]], s["write"], opts)}
        for s in states
    ]
    if not opts.get("wait"):
        return {"completed": False, "copies": copies}

    for c in copies:
        task = es.wait_for_task(c["task"], opts)
        es.refresh(c["dest"], opts)
        response = task.get("response") or {}
        error = task.get("error")
        failures = response.get("failures") or []
        c.update({
            "completed": True,
            "created": response.get("created", 0),
            "versionConflicts": response.get("version_conflicts", 0),
            "failures": len(failures),
            "error": (error or {}).get("reason") if error else (failures[0].get("cause", {}).get("reason") if failures else None),
        })
    return {"completed": True, "copies": copies}


def compare(opts={}):
    """Compare doc counts between each model's source index and its write index.

    :param dict opts: sources() opts, plus models() and showcase_es_admin opts.
    :returns: {ok, counts: [{model, source, dest, sourceCount, destCount, ok}]}
    :rtype: dict
    """
    source_for = sources(opts)
    counts = []
    for s in model_states(opts):
        source = source_for.get(s["model"])
        if not source:
            continue
        source_count = es.count(source, opts)
        dest_count = es.count(s["write"], opts) if s["write"] else 0
        counts.append({
            "model": s["model"], "source": source, "dest": s["write"],
            "sourceCount": source_count, "destCount": dest_count, "ok": dest_count >= source_count,
        })
    return {"ok": all(c["ok"] for c in counts), "counts": counts}


def check_migrated(version, opts={}):
    """Count docs per model not yet rebuilt by the ETL for a version's major.

    A doc is stale when its schemaMajor stamp is missing or another major, e.g.
    _reindex copies after a major bump. Models whose index doesn't map the stamp
    (ones digtk doesn't write) are skipped.

    :param str version: Schema version whose indexes to check.
    :param dict opts: models() and showcase_es_admin opts.
    :returns: {version, major, ok, models: [{model, index, total, stale}], skipped: [model], missing: [index]}
    :rtype: dict
    :raises ValueError: On a bad version.
    """
    major = parse_version(version)[0]
    query = {"bool": {"must_not": [{"term": {STAMP_FIELD: major}}]}}
    out = {"version": version, "major": major, "models": [], "skipped": [], "missing": []}
    for model in models(opts):
        index = index_name(model, version)
        if not es.index_exists(index, opts):
            out["missing"].append(index)
        elif not es.has_field(index, STAMP_FIELD, opts):
            out["skipped"].append(model)
        else:
            es.refresh(index, opts)
            out["models"].append({
                "model": model, "index": index,
                "total": es.count(index, opts), "stale": es.count(index, {**opts, "query": query}),
            })
    out["ok"] = not out["missing"] and all(m["stale"] == 0 for m in out["models"])
    return out


def delete_indexes(opts={}):
    """Delete one version's indexes and/or named indexes, refusing aliased ones.

    The website reads an unaliased index (its ES_SCHEMA_VERSION), so callers must
    make sure it has moved off the version first.

    :param dict opts: 'schema_version', 'indexes' (list), plus models() and
        showcase_es_admin opts.
    :returns: {deleted: [...], missing: [...]}
    :rtype: dict
    :raises ValueError: If neither is given, or the version is bad.
    """
    names = list(opts.get("indexes") or [])
    if opts.get("schema_version"):
        parse_version(opts["schema_version"])
        names = [index_name(m, opts["schema_version"]) for m in models(opts)] + names
    if not names:
        raise ValueError("schema_version or indexes is required")

    # check every alias first so nothing is half-deleted
    aliased = [n for n in names if es.get_index_aliases(n, opts)]
    if aliased:
        raise RuntimeError(f"refusing to delete {', '.join(aliased)}: an alias still points at them")

    deleted, missing = [], []
    for name in names:
        (deleted if es.delete_index(name, opts) else missing).append(name)
    return {"deleted": deleted, "missing": missing}
