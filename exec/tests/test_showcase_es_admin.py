import json

import httpx
import pytest

from digtk.lib import showcase_es_admin as es

HOST = "http://es.test:9200"


def mock(routes, calls=None):
    """MockTransport routing (method, path) to (status, body)."""
    calls = [] if calls is None else calls

    def handler(request):
        calls.append(request)
        key = (request.method, request.url.path)
        if key not in routes:
            return httpx.Response(404, json={"error": {"type": "not_found", "reason": f"no route {key}"}})
        status, body = routes[key]
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status)
    return {"host": HOST, "transport": httpx.MockTransport(handler)}


def body_of(request):
    return json.loads(request.content) if request.content else None


def test_get_state_joins_counts_versions_and_aliases():
    opts = mock({
        ("GET", "/_cat/indices"): (200, [
            {"index": "item-2.0.0", "docs.count": "4", "health": "green", "status": "open"},
            {"index": ".kibana", "docs.count": "1", "health": "green", "status": "open"},
            {"index": "item-1.0.0", "docs.count": "5", "health": "green", "status": "open"},
        ]),
        ("GET", "/_alias"): (200, {
            "item-1.0.0": {"aliases": {"item-read": {}}},
            "item-2.0.0": {"aliases": {"item-write": {}}},
            ".kibana": {"aliases": {}},
        }),
        ("GET", "/item-1.0.0,item-2.0.0/_mapping"): (200, {
            "item-1.0.0": {"mappings": {"_meta": {"version": "1.0.0"}}},
            "item-2.0.0": {"mappings": {}},
        }),
    })

    state = es.get_state(opts)

    assert [i["index"] for i in state["indexes"]] == ["item-1.0.0", "item-2.0.0"]
    assert state["indexes"][0] == {
        "index": "item-1.0.0", "version": "1.0.0", "docs": 5, "health": "green", "status": "open", "aliases": ["item-read"],
    }
    assert state["indexes"][1]["version"] is None
    assert state["aliases"] == {"item-read": ["item-1.0.0"], "item-write": ["item-2.0.0"]}


def test_get_alias_targets_empty_when_missing():
    assert es.get_alias_targets("nope-read", mock({})) == []
    opts = mock({("GET", "/_alias/item-read"): (200, {"item-1.0.0": {"aliases": {"item-read": {}}}})})
    assert es.get_alias_targets("item-read", opts) == ["item-1.0.0"]


def test_index_exists():
    opts = mock({("HEAD", "/item-1.0.0"): (200, None)})
    assert es.index_exists("item-1.0.0", opts) is True
    assert es.index_exists("item-9.0.0", opts) is False


def test_create_index_sends_body_with_meta():
    calls = []
    body = {"settings": {"analysis": {}}, "mappings": {"properties": {"name": {"type": "text"}}, "_meta": {"version": "1.0.0", "x": 1}}}
    es.create_index("item-2.0.0", {
        **mock({("PUT", "/item-2.0.0"): (200, {"acknowledged": True})}, calls), "body": body, "meta": {"version": "2.0.0"},
    })
    assert body_of(calls[0]) == {
        "settings": {"analysis": {}},
        "mappings": {"properties": {"name": {"type": "text"}}, "_meta": {"version": "2.0.0", "x": 1}},
    }
    assert body["mappings"]["_meta"]["version"] == "1.0.0"


def test_update_aliases_is_one_call():
    calls = []
    actions = [{"remove": {"index": "item-1.0.0", "alias": "item-write"}}, {"add": {"index": "item-2.0.0", "alias": "item-write"}}]
    es.update_aliases(actions, mock({("POST", "/_aliases"): (200, {"acknowledged": True})}, calls))
    assert len(calls) == 1
    assert body_of(calls[0]) == {"actions": actions}


def test_start_reindex_is_async_and_never_overwrites():
    calls = []
    task = es.start_reindex("item-1.0.0", "item-2.0.0", mock({("POST", "/_reindex"): (200, {"task": "n:1"})}, calls))
    assert task == "n:1"
    assert calls[0].url.params["wait_for_completion"] == "false"
    assert body_of(calls[0]) == {
        "source": {"index": "item-1.0.0"},
        "dest": {"index": "item-2.0.0", "op_type": "create"},
        "conflicts": "proceed",
    }


def test_wait_for_task_polls_until_completed(monkeypatch):
    bodies = iter([{"completed": False}, {"completed": False}, {"completed": True, "response": {"created": 3}}])
    monkeypatch.setattr(es, "get_task", lambda task_id, opts={}: next(bodies))
    sleeps, polls = [], []
    task = es.wait_for_task("n:1", {"poll_interval": 2, "sleep": sleeps.append, "on_poll": polls.append})
    assert task["response"]["created"] == 3
    assert sleeps == [2, 2]
    assert len(polls) == 3


def test_count_with_query_and_has_field():
    calls = []
    opts = mock({
        ("POST", "/item-2.0.0/_count"): (200, {"count": 3}),
        ("GET", "/item-2.0.0/_mapping/field/schemaMajor"): (200, {"item-2.0.0": {"mappings": {"schemaMajor": {}}}}),
        ("GET", "/item-1.0.0/_mapping/field/schemaMajor"): (200, {"item-1.0.0": {"mappings": {}}}),
    }, calls)
    query = {"bool": {"must_not": [{"term": {"schemaMajor": 2}}]}}
    assert es.count("item-2.0.0", {**opts, "query": query}) == 3
    assert body_of(calls[0]) == {"query": query}
    assert es.has_field("item-2.0.0", "schemaMajor", opts) is True
    assert es.has_field("item-1.0.0", "schemaMajor", opts) is False


def test_count_and_refresh():
    calls = []
    opts = mock({("GET", "/item-read/_count"): (200, {"count": 7}), ("POST", "/item-2.0.0/_refresh"): (200, {})}, calls)
    assert es.count("item-read", opts) == 7
    es.refresh("item-2.0.0", opts)
    assert calls[-1].method == "POST"


def test_delete_index_refuses_aliased():
    opts = mock({("GET", "/item-1.0.0/_alias"): (200, {"item-1.0.0": {"aliases": {"item-read": {}}}})})
    with pytest.raises(RuntimeError, match="item-read"):
        es.delete_index("item-1.0.0", opts)


def test_delete_index_reports_missing():
    opts = mock({
        ("GET", "/item-1.0.0/_alias"): (200, {"item-1.0.0": {"aliases": {}}}),
        ("DELETE", "/item-1.0.0"): (200, {"acknowledged": True}),
    })
    assert es.delete_index("item-1.0.0", opts) is True
    assert es.delete_index("item-9.0.0", opts) is False


def test_error_status_raises_with_es_reason():
    opts = mock({("PUT", "/item-2.0.0"): (400, {"error": {"type": "resource_already_exists_exception", "reason": "index [item-2.0.0] already exists"}})})
    with pytest.raises(RuntimeError, match="already exists"):
        es.create_index("item-2.0.0", opts)


def test_connection_error_raises_runtime_error():
    def handler(request):
        raise httpx.ConnectError("refused")
    with pytest.raises(RuntimeError, match="es.test"):
        es.count("item-read", {"host": HOST, "transport": httpx.MockTransport(handler)})
