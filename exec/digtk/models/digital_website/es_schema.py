"""
Versioned Elasticsearch indexes for the showcase website.

Every showcase ES model (CONFIG["showcase"]["es_schema_models"]) moves to a new
schema version together. Indexes are named <model>-<version>; the website reads
<model>-read and digtk writes <model>-write. The website owns the mappings: it
registers a <model> index template for <model>-*, so creating an index by name
picks them up. The version is chosen by the caller, e.g. a dagster job's config.
"""
import re

from digtk.lib import showcase_es_admin as es
from digtk.lib.config import CONFIG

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
    """Format state() as text: where each alias points, then every index.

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
        targets = {k: state_result["aliases"].get(f"{model}-{k}", []) for k in ("read", "write")}
        if not targets["read"] or not targets["write"]:
            status = "missing alias"
        elif len(targets["read"]) > 1 or len(targets["write"]) > 1:
            status = "split alias"
        elif targets["read"] != targets["write"]:
            status = "migrating"
        else:
            status = "in sync"
        for kind in ("read", "write"):
            alias_rows.append([
                model if kind == "read" else "",
                f"{kind} ->",
                ", ".join(describe(t) for t in targets[kind]) or "(none)",
                status if kind == "read" else "",
            ])

    index_rows = [["INDEX", "VERSION", "DOCS", "HEALTH", "ALIASES"]] + [
        [i["index"], i["version"] or "-", str(i["docs"]), i.get("health") or "-", ", ".join(i["aliases"]) or "(none)"]
        for i in state_result["indexes"]
    ]

    lines = ["Aliases:"] + ["  " + line for line in _columns(alias_rows)]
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
    """Each model's read and write alias targets and their versions.

    :param dict opts: models() and showcase_es_admin opts.
    :returns: [{model, read, write, read_version, write_version}]; read/write are
        None when the alias is missing.
    :rtype: list
    :raises RuntimeError: If an alias points at more than one index.
    """
    full = es.get_state(opts)
    versions = {i["index"]: i["version"] for i in full["indexes"]}
    out = []
    for model in models(opts):
        entry = {"model": model}
        for kind in ("read", "write"):
            targets = full["aliases"].get(f"{model}-{kind}", [])
            if len(targets) > 1:
                raise RuntimeError(f"{model}-{kind} points at {len(targets)} indexes ({', '.join(targets)}); fix it by hand")
            entry[kind] = targets[0] if targets else None
            entry[f"{kind}_version"] = versions.get(entry[kind]) if entry[kind] else None
        out.append(entry)
    return out


def create_indexes(version, opts={}):
    """Create <model>-<version> for every model from the website's index templates.

    Refused, unless opts['force'], when a migration wasn't promoted (read and
    write differ), current versions are mixed, the version isn't newer, or an
    index already exists. Always refused when a template is missing or an
    existing index has aliases.

    :param str version: New schema version, x.y.z.
    :param dict opts: 'force', plus models() and showcase_es_admin opts.
    :returns: {version, indexes: [{model, index, previousWriteIndex, recreated}]}
    :rtype: dict
    :raises RuntimeError: When refused.
    :raises ValueError: On a bad version.
    """
    parse_version(version)
    names = models(opts)

    no_template = [m for m in names if not es.template_exists(m, opts)]
    if no_template:
        raise RuntimeError(
            f"no index template for {', '.join(no_template)}; deploy the showcase website so its init registers them"
        )

    states = model_states(opts)
    missing = [s["model"] for s in states if not s["read"] or not s["write"]]
    if missing:
        raise RuntimeError(f"missing read/write aliases for {', '.join(missing)}; run the showcase website's init first")

    if not opts.get("force"):
        _check_can_migrate(version, states, opts)

    indexes = []
    for s in states:
        index = index_name(s["model"], version)
        recreated = False
        if es.index_exists(index, opts):
            if es.get_index_aliases(index, opts):
                raise RuntimeError(f"refusing to recreate '{index}': an alias points at it")
            es.delete_index(index, opts)
            recreated = True
        es.create_index(index, {**opts, "meta": {"version": version}})
        indexes.append({"model": s["model"], "index": index, "previousWriteIndex": s["write"], "recreated": recreated})
    return {"version": version, "indexes": indexes}


def _check_can_migrate(version, states, opts):
    """Safety checks before creating a new version's indexes.

    :param str version: New schema version.
    :param list states: model_states() result.
    :param dict opts: showcase_es_admin opts.
    :raises RuntimeError: When a check fails.
    """
    unpromoted = [s for s in states if s["read"] != s["write"]]
    if unpromoted:
        detail = ", ".join(f"{s['model']} ({s['read']} / {s['write']})" for s in unpromoted)
        raise RuntimeError(f"read and write point at different indexes for {detail}; promote or roll back the last migration, or force")

    current = sorted({s["write_version"] or "unversioned" for s in states})
    if len(current) > 1:
        raise RuntimeError(f"indexes are on mixed schema versions ({', '.join(current)}); force to migrate them together")
    if current[0] != "unversioned" and _VERSION.match(current[0]) and parse_version(version) <= parse_version(current[0]):
        raise RuntimeError(f"schema {version} is not newer than the current {current[0]}; pick a higher version or force")

    existing = [index_name(s["model"], version) for s in states if es.index_exists(index_name(s["model"], version), opts)]
    if existing:
        raise RuntimeError(f"{', '.join(existing)} already exist; force to recreate them")


def set_aliases(type, version, opts={}):
    """Point every model's read or write alias at <model>-<version> in one atomic call.

    :param str type: 'read' or 'write'.
    :param str version: Schema version.
    :param dict opts: models() and showcase_es_admin opts.
    :returns: {type, version, changed, aliases: [{alias, index, previous}]}
    :rtype: dict
    :raises ValueError: On a bad type or version.
    :raises RuntimeError: If a target index is missing.
    """
    if type not in ("read", "write"):
        raise ValueError(f"alias type must be read or write, got '{type}'")
    parse_version(version)

    names = models(opts)
    missing = [index_name(m, version) for m in names if not es.index_exists(index_name(m, version), opts)]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} don't exist; run create-indexes first")

    actions = []
    aliases = []
    for model in names:
        alias = f"{model}-{type}"
        index = index_name(model, version)
        previous = es.get_alias_targets(alias, opts)
        aliases.append({"alias": alias, "index": index, "previous": previous})
        if previous == [index]:
            continue
        actions += [{"remove": {"index": p, "alias": alias}} for p in previous]
        actions.append({"add": {"index": index, "alias": alias}})

    if actions:
        es.update_aliases(actions, opts)
    return {"type": type, "version": version, "changed": bool(actions), "aliases": aliases}


def copy(opts={}):
    """Copy each model's read index into its write index with _reindex.

    Docs already in the write index (written since the alias switch) are kept.

    :param dict opts: 'wait', 'poll_interval', 'on_poll', 'sleep', plus models()
        and showcase_es_admin opts.
    :returns: {completed, copies: [{model, source, dest, task, ...}]}; with wait,
        each copy also has created, versionConflicts, failures and error.
    :rtype: dict
    :raises RuntimeError: If a model's read and write are the same index.
    """
    states = model_states(opts)
    same = [s["model"] for s in states if s["read"] == s["write"]]
    if same:
        raise RuntimeError(
            f"read and write are the same index for {', '.join(same)}; run create-indexes and set-alias write first"
        )

    copies = [
        {"model": s["model"], "source": s["read"], "dest": s["write"], "task": es.start_reindex(s["read"], s["write"], opts)}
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
    """Compare doc counts between each model's read and write index.

    :param dict opts: models() and showcase_es_admin opts.
    :returns: {ok, counts: [{model, source, dest, sourceCount, destCount, ok}]}
    :rtype: dict
    """
    counts = []
    for s in model_states(opts):
        source_count = es.count(s["read"], opts) if s["read"] else 0
        dest_count = es.count(s["write"], opts) if s["write"] else 0
        counts.append({
            "model": s["model"], "source": s["read"], "dest": s["write"],
            "sourceCount": source_count, "destCount": dest_count, "ok": dest_count >= source_count,
        })
    return {"ok": all(c["ok"] for c in counts), "counts": counts}


def delete_indexes(opts={}):
    """Delete one version's indexes and/or named indexes, refusing aliased ones.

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
