"""
Elasticsearch index/alias admin calls over the ES REST API.

Generic primitives (state, aliases, index create/delete, _reindex tasks, counts)
used by digtk.models.digital_website.es_schema. Talks to
CONFIG["showcase"]["es_host"] unless opts['host'] is given.
"""
import time
import urllib.parse

import httpx

from digtk.lib.config import CONFIG

REQUEST_TIMEOUT_S = 60.0


def _url(path, opts):
    """Build a full ES url.

    :param str path: Path starting with '/'.
    :param dict opts: May hold 'host'.
    :returns: Absolute url.
    :rtype: str
    """
    host = (opts.get("host") or CONFIG["showcase"]["es_host"]).rstrip("/")
    return f"{host}{path}"


def _quote(name):
    """URL-quote an index, alias or task name.

    :param str name: Name to quote.
    :returns: Quoted name.
    :rtype: str
    """
    return urllib.parse.quote(name, safe="")


def _request(method, path, opts={}):
    """Send one ES request.

    :param str method: HTTP method.
    :param str path: Path starting with '/'.
    :param dict opts: 'json', 'params', 'host', 'timeout', 'transport' (httpx, for tests),
        'ok' (extra status codes that aren't errors, e.g. (404,)).
    :returns: The response.
    :rtype: httpx.Response
    :raises RuntimeError: On a connection failure or an error status.
    """
    url = _url(path, opts)
    with httpx.Client(timeout=opts.get("timeout", REQUEST_TIMEOUT_S), transport=opts.get("transport")) as client:
        try:
            resp = client.request(method, url, json=opts.get("json"), params=opts.get("params"))
        except httpx.HTTPError as e:
            raise RuntimeError(f"{method} {url} failed: {e}") from e

    if resp.status_code >= 400 and resp.status_code not in opts.get("ok", ()):
        raise RuntimeError(f"{method} {url} failed ({resp.status_code}): {_reason(resp)}")
    return resp


def _reason(resp):
    """The ES error reason from a failed response.

    :param httpx.Response resp: Failed response.
    :returns: error.reason when present, else the body text.
    :rtype: str
    """
    try:
        error = resp.json().get("error")
    except ValueError:
        return resp.text
    if isinstance(error, dict):
        return error.get("reason") or error.get("type") or resp.text
    return error or resp.text


def get_state(opts={}):
    """Every non-hidden index with doc count, health, schema version and aliases.

    :param dict opts: _request() opts.
    :returns: {indexes: [{index, version, docs, health, status, aliases}], aliases: {alias: [index]}}
    :rtype: dict
    """
    rows = _request("GET", "/_cat/indices", {
        **opts, "params": {"format": "json", "h": "index,docs.count,health,status"},
    }).json()
    rows = sorted((r for r in rows if not r["index"].startswith(".")), key=lambda r: r["index"])
    alias_info = _request("GET", "/_alias", opts).json()

    versions = {}
    if rows:
        mappings = _request("GET", f"/{','.join(_quote(r['index']) for r in rows)}/_mapping", opts).json()
        versions = {i: ((m.get("mappings") or {}).get("_meta") or {}).get("version") for i, m in mappings.items()}

    aliases = {}
    indexes = []
    for row in rows:
        names = sorted((alias_info.get(row["index"]) or {}).get("aliases", {}).keys())
        for name in names:
            aliases.setdefault(name, []).append(row["index"])
        indexes.append({
            "index": row["index"],
            "version": versions.get(row["index"]),
            "docs": int(row.get("docs.count") or 0),
            "health": row.get("health"),
            "status": row.get("status"),
            "aliases": names,
        })
    return {"indexes": indexes, "aliases": aliases}


def get_alias_targets(alias, opts={}):
    """Indexes an alias points at.

    :param str alias: Alias name.
    :param dict opts: _request() opts.
    :returns: Sorted index names; empty if the alias doesn't exist.
    :rtype: list
    """
    resp = _request("GET", f"/_alias/{_quote(alias)}", {**opts, "ok": (404,)})
    if resp.status_code == 404:
        return []
    return sorted(resp.json().keys())


def get_index_aliases(index, opts={}):
    """Aliases pointing at an index.

    :param str index: Index name.
    :param dict opts: _request() opts.
    :returns: Sorted alias names; empty if the index doesn't exist.
    :rtype: list
    """
    resp = _request("GET", f"/{_quote(index)}/_alias", {**opts, "ok": (404,)})
    if resp.status_code == 404:
        return []
    return sorted((resp.json().get(index) or {}).get("aliases", {}).keys())


def index_exists(index, opts={}):
    """Whether an index exists.

    :param str index: Index name.
    :param dict opts: _request() opts.
    :rtype: bool
    """
    return _request("HEAD", f"/{_quote(index)}", {**opts, "ok": (404,)}).status_code == 200


def create_index(index, opts={}):
    """Create an index with the given settings and mappings.

    :param str index: Index name.
    :param dict opts: 'body' ({settings, mappings}), 'meta' (dict merged into
        mappings._meta), plus _request() opts.
    :returns: ES response body.
    :rtype: dict
    """
    body = dict(opts.get("body") or {})
    if opts.get("meta"):
        mappings = dict(body.get("mappings") or {})
        mappings["_meta"] = {**(mappings.get("_meta") or {}), **opts["meta"]}
        body["mappings"] = mappings
    return _request("PUT", f"/{_quote(index)}", {**opts, "json": body or None}).json()


def update_aliases(actions, opts={}):
    """Apply alias add/remove actions in one atomic call.

    :param list actions: ES alias actions, e.g. [{"add": {"index": i, "alias": a}}].
    :param dict opts: _request() opts.
    :returns: ES response body.
    :rtype: dict
    """
    return _request("POST", "/_aliases", {**opts, "json": {"actions": actions}}).json()


def start_reindex(source, dest, opts={}):
    """Start an async _reindex that never overwrites docs already in dest.

    :param str source: Source index.
    :param str dest: Destination index.
    :param dict opts: _request() opts.
    :returns: Task id.
    :rtype: str
    """
    resp = _request("POST", "/_reindex", {
        **opts,
        "params": {"wait_for_completion": "false"},
        "json": {
            "source": {"index": source},
            "dest": {"index": dest, "op_type": "create"},
            "conflicts": "proceed",
        },
    })
    return resp.json()["task"]


def get_task(task_id, opts={}):
    """A task's status.

    :param str task_id: Task id from start_reindex().
    :param dict opts: _request() opts.
    :returns: ES task body ({completed, task, response?, error?}).
    :rtype: dict
    """
    return _request("GET", f"/_tasks/{_quote(task_id)}", opts).json()


def wait_for_task(task_id, opts={}):
    """Poll a task until it completes.

    :param str task_id: Task id.
    :param dict opts: 'poll_interval' (seconds, default 10), 'on_poll' (called with
        each task body), 'sleep' (for tests), plus _request() opts.
    :returns: The completed task body.
    :rtype: dict
    """
    sleep = opts.get("sleep", time.sleep)
    while True:
        task = get_task(task_id, opts)
        if opts.get("on_poll"):
            opts["on_poll"](task)
        if task.get("completed"):
            return task
        sleep(opts.get("poll_interval", 10))


def refresh(index, opts={}):
    """Refresh an index so counts and searches see recent writes.

    :param str index: Index name.
    :param dict opts: _request() opts.
    """
    _request("POST", f"/{_quote(index)}/_refresh", opts)


def count(index, opts={}):
    """Number of docs in an index or alias, optionally matching a query.

    :param str index: Index or alias name.
    :param dict opts: 'query' (ES query dict), plus _request() opts.
    :rtype: int
    """
    if opts.get("query"):
        return _request("POST", f"/{_quote(index)}/_count", {**opts, "json": {"query": opts["query"]}}).json()["count"]
    return _request("GET", f"/{_quote(index)}/_count", opts).json()["count"]


def has_field(index, field, opts={}):
    """Whether an index's mapping defines a field.

    :param str index: Index name.
    :param str field: Field path, e.g. 'schemaMajor'.
    :param dict opts: _request() opts.
    :rtype: bool
    """
    body = _request("GET", f"/{_quote(index)}/_mapping/field/{_quote(field)}", opts).json()
    return any(field in (m.get("mappings") or {}) for m in body.values())


def delete_index(index, opts={}):
    """Delete an index, refusing one that any alias points at.

    :param str index: Index name.
    :param dict opts: _request() opts.
    :returns: True if deleted, False if it didn't exist.
    :rtype: bool
    :raises RuntimeError: If an alias points at it.
    """
    aliases = get_index_aliases(index, opts)
    if aliases:
        raise RuntimeError(f"refusing to delete '{index}': aliases {', '.join(aliases)} point at it")
    resp = _request("DELETE", f"/{_quote(index)}", {**opts, "ok": (404,)})
    return resp.status_code != 404
