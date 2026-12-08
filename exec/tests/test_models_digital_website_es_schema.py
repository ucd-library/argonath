import pytest

from digtk.lib import showcase_es_admin
from digtk.models.digital_website import es_schema

MODELS = ["item", "collection"]


class FakeEs:
    """In-memory stand-in for digtk.lib.showcase_es_admin."""

    def __init__(self, indexes, aliases, templates=("item", "collection")):
        self.indexes = dict(indexes)  # index -> {"version", "docs"}
        self.aliases = {a: list(t) for a, t in aliases.items()}
        self.templates = set(templates)
        self.calls = []
        self.tasks = {}

    def install(self, monkeypatch):
        for name in ("get_state", "get_alias_targets", "get_index_aliases", "index_exists", "template_exists",
                     "create_index", "update_aliases", "start_reindex", "wait_for_task", "refresh", "count", "delete_index"):
            monkeypatch.setattr(showcase_es_admin, name, getattr(self, name))

    def get_state(self, opts={}):
        return {
            "indexes": [{"index": i, "version": v["version"], "docs": v["docs"],
                         "aliases": sorted(a for a, t in self.aliases.items() if i in t)} for i, v in sorted(self.indexes.items())],
            "aliases": {a: sorted(t) for a, t in self.aliases.items() if t},
        }

    def get_alias_targets(self, alias, opts={}):
        return sorted(self.aliases.get(alias, []))

    def get_index_aliases(self, index, opts={}):
        return sorted(a for a, t in self.aliases.items() if index in t)

    def index_exists(self, index, opts={}):
        return index in self.indexes

    def template_exists(self, name, opts={}):
        return name in self.templates

    def create_index(self, index, opts={}):
        self.calls.append(("create", index, opts.get("meta")))
        self.indexes[index] = {"version": (opts.get("meta") or {}).get("version"), "docs": 0}

    def update_aliases(self, actions, opts={}):
        self.calls.append(("aliases", actions))
        for a in actions:
            if "remove" in a:
                self.aliases[a["remove"]["alias"]].remove(a["remove"]["index"])
            else:
                self.aliases.setdefault(a["add"]["alias"], []).append(a["add"]["index"])

    def start_reindex(self, source, dest, opts={}):
        task = f"t:{source}"
        self.tasks[task] = (source, dest)
        return task

    def wait_for_task(self, task_id, opts={}):
        source, dest = self.tasks[task_id]
        created = self.indexes[source]["docs"]
        self.indexes[dest]["docs"] += created
        return {"completed": True, "response": {"created": created, "version_conflicts": 0, "failures": []}}

    def refresh(self, index, opts={}):
        self.calls.append(("refresh", index))

    def count(self, index, opts={}):
        target = self.aliases.get(index, [index])[0]
        return self.indexes[target]["docs"]

    def delete_index(self, index, opts={}):
        self.calls.append(("delete", index))
        return self.indexes.pop(index, None) is not None


@pytest.fixture
def opts():
    return {"models": MODELS}


def promoted(version="1.0.0", docs=5):
    indexes = {f"{m}-{version}": {"version": version, "docs": docs} for m in MODELS}
    aliases = {}
    for m in MODELS:
        aliases[f"{m}-read"] = [f"{m}-{version}"]
        aliases[f"{m}-write"] = [f"{m}-{version}"]
    return indexes, aliases


def test_models_default_from_config():
    assert es_schema.models() == ["application", "collection", "item", "page-search"]


def test_parse_version_rejects_non_xyz():
    assert es_schema.parse_version("2.10.0") == (2, 10, 0)
    for bad in ("2.0", "v2.0.0", "2.0.0-rc.1", ""):
        with pytest.raises(ValueError):
            es_schema.parse_version(bad)


def test_create_indexes_creates_every_model_with_version_meta(monkeypatch, opts):
    fake = FakeEs(*promoted())
    fake.install(monkeypatch)

    result = es_schema.create_indexes("2.0.0", opts)

    assert result["version"] == "2.0.0"
    assert [(i["index"], i["previousWriteIndex"]) for i in result["indexes"]] == [
        ("item-2.0.0", "item-1.0.0"), ("collection-2.0.0", "collection-1.0.0"),
    ]
    assert ("create", "item-2.0.0", {"version": "2.0.0"}) in fake.calls


def test_create_indexes_requires_templates(monkeypatch, opts):
    FakeEs(*promoted(), templates=("item",)).install(monkeypatch)
    with pytest.raises(RuntimeError, match="no index template for collection"):
        es_schema.create_indexes("2.0.0", opts)


def test_create_indexes_refuses_older_version(monkeypatch, opts):
    FakeEs(*promoted("1.2.0")).install(monkeypatch)
    with pytest.raises(RuntimeError, match="not newer"):
        es_schema.create_indexes("1.1.9", opts)


def test_create_indexes_compares_numerically(monkeypatch, opts):
    FakeEs(*promoted("1.9.0")).install(monkeypatch)
    assert es_schema.create_indexes("1.10.0", opts)["version"] == "1.10.0"


def test_create_indexes_refuses_unpromoted(monkeypatch, opts):
    indexes, aliases = promoted()
    indexes["item-2.0.0"] = {"version": "2.0.0", "docs": 0}
    aliases["item-write"] = ["item-2.0.0"]
    FakeEs(indexes, aliases).install(monkeypatch)
    with pytest.raises(RuntimeError, match="read and write point at different indexes"):
        es_schema.create_indexes("3.0.0", opts)


def test_create_indexes_refuses_existing_unless_force(monkeypatch, opts):
    indexes, aliases = promoted()
    indexes["item-2.0.0"] = {"version": "2.0.0", "docs": 3}
    fake = FakeEs(indexes, aliases)
    fake.install(monkeypatch)

    with pytest.raises(RuntimeError, match="already exist"):
        es_schema.create_indexes("2.0.0", opts)

    result = es_schema.create_indexes("2.0.0", {**opts, "force": True})
    assert result["indexes"][0]["recreated"] is True
    assert ("delete", "item-2.0.0") in fake.calls


def test_create_indexes_never_recreates_aliased(monkeypatch, opts):
    FakeEs(*promoted("2.0.0")).install(monkeypatch)
    with pytest.raises(RuntimeError, match="refusing to recreate 'item-2.0.0'"):
        es_schema.create_indexes("2.0.0", {**opts, "force": True})


def test_set_aliases_switches_every_model_atomically(monkeypatch, opts):
    indexes, aliases = promoted()
    indexes.update({f"{m}-2.0.0": {"version": "2.0.0", "docs": 0} for m in MODELS})
    fake = FakeEs(indexes, aliases)
    fake.install(monkeypatch)

    result = es_schema.set_aliases("write", "2.0.0", opts)

    alias_calls = [c for c in fake.calls if c[0] == "aliases"]
    assert len(alias_calls) == 1
    assert result["changed"] is True
    assert result["aliases"][0] == {"alias": "item-write", "index": "item-2.0.0", "previous": ["item-1.0.0"]}
    assert fake.aliases["item-write"] == ["item-2.0.0"]
    assert fake.aliases["item-read"] == ["item-1.0.0"]

    assert es_schema.set_aliases("write", "2.0.0", opts)["changed"] is False


def test_set_aliases_refuses_missing_targets(monkeypatch, opts):
    FakeEs(*promoted()).install(monkeypatch)
    with pytest.raises(RuntimeError, match="item-2.0.0, collection-2.0.0 don't exist"):
        es_schema.set_aliases("read", "2.0.0", opts)


def test_set_aliases_rejects_bad_type(opts):
    with pytest.raises(ValueError):
        es_schema.set_aliases("both", "2.0.0", opts)


def migrating():
    indexes, aliases = promoted()
    indexes.update({f"{m}-2.0.0": {"version": "2.0.0", "docs": 0} for m in MODELS})
    for m in MODELS:
        aliases[f"{m}-write"] = [f"{m}-2.0.0"]
    return indexes, aliases


def test_copy_without_wait_returns_tasks(monkeypatch, opts):
    FakeEs(*migrating()).install(monkeypatch)
    result = es_schema.copy(opts)
    assert result["completed"] is False
    assert result["copies"][0] == {"model": "item", "source": "item-1.0.0", "dest": "item-2.0.0", "task": "t:item-1.0.0"}


def test_copy_wait_records_results_and_refreshes(monkeypatch, opts):
    fake = FakeEs(*migrating())
    fake.install(monkeypatch)

    result = es_schema.copy({**opts, "wait": True})

    assert result["completed"] is True
    assert result["copies"][0]["created"] == 5
    assert result["copies"][0]["error"] is None
    assert ("refresh", "item-2.0.0") in fake.calls


def test_copy_refuses_when_read_equals_write(monkeypatch, opts):
    FakeEs(*promoted()).install(monkeypatch)
    with pytest.raises(RuntimeError, match="same index"):
        es_schema.copy(opts)


def test_compare(monkeypatch, opts):
    fake = FakeEs(*migrating())
    fake.install(monkeypatch)
    assert es_schema.compare(opts)["ok"] is False

    es_schema.copy({**opts, "wait": True})
    result = es_schema.compare(opts)
    assert result["ok"] is True
    assert result["counts"][0] == {
        "model": "item", "source": "item-1.0.0", "dest": "item-2.0.0", "sourceCount": 5, "destCount": 5, "ok": True,
    }


def test_delete_indexes_by_version_and_name(monkeypatch, opts):
    indexes, aliases = promoted("2.0.0")
    indexes.update({"item-1.0.0": {"version": "1.0.0", "docs": 5}, "item-123": {"version": None, "docs": 1}})
    FakeEs(indexes, aliases).install(monkeypatch)

    result = es_schema.delete_indexes({**opts, "schema_version": "1.0.0", "indexes": ["item-123"]})

    assert result == {"deleted": ["item-1.0.0", "item-123"], "missing": ["collection-1.0.0"]}


def test_delete_indexes_refuses_aliased_before_deleting_anything(monkeypatch, opts):
    indexes, aliases = promoted("1.0.0")
    indexes["item-123"] = {"version": None, "docs": 1}
    fake = FakeEs(indexes, aliases)
    fake.install(monkeypatch)

    with pytest.raises(RuntimeError, match="item-1.0.0"):
        es_schema.delete_indexes({**opts, "indexes": ["item-123", "item-1.0.0"]})
    assert not [c for c in fake.calls if c[0] == "delete"]


def test_delete_indexes_requires_something(opts):
    with pytest.raises(ValueError):
        es_schema.delete_indexes(opts)


def test_state_refreshes_model_indexes_before_counting(monkeypatch, opts):
    indexes, aliases = migrating()
    fake = FakeEs(indexes, aliases)
    fake.install(monkeypatch)

    es_schema.state(opts)

    assert ("refresh", "item-*,collection-*") in fake.calls


def test_state_report_shows_aliases_then_every_index(monkeypatch, opts):
    indexes, aliases = migrating()
    indexes["item-1796318256761"] = {"version": None, "docs": 18}
    FakeEs(indexes, aliases).install(monkeypatch)

    report = es_schema.state_report(es_schema.state(opts), opts)
    text = "\n".join(report)

    assert report[0] == "Aliases:"
    item_read = next(line for line in report if line.strip().startswith("item"))
    assert " ".join(item_read.split()) == "item read -> item-1.0.0 (v1.0.0, 5 docs) migrating"
    assert " ".join(report[report.index(item_read) + 1].split()) == "write -> item-2.0.0 (v2.0.0, 0 docs)"
    assert "Indexes (5):" in text
    legacy = next(line for line in report if "item-1796318256761" in line and "VERSION" not in line)
    assert legacy.split()[1:3] == ["-", "18"]
    assert legacy.rstrip().endswith("(none)")


def test_state_report_flags_missing_alias(monkeypatch, opts):
    indexes, aliases = promoted()
    del aliases["collection-write"]
    FakeEs(indexes, aliases).install(monkeypatch)

    report = es_schema.state_report(es_schema.state(opts), opts)

    collection = next(line for line in report if line.strip().startswith("collection"))
    assert "missing alias" in collection
    assert " ".join(report[report.index(collection) + 1].split()) == "write -> (none)"
