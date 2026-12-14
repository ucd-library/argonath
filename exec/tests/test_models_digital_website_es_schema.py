import json

import pytest

from digtk.lib import fs, showcase_es_admin, showcase_index
from digtk.models.digital_website import es_schema

MODELS = ["item", "collection"]


class FakeEs:
    """In-memory stand-in for digtk.lib.showcase_es_admin."""

    def __init__(self, indexes, aliases, configs=None):
        self.indexes = dict(indexes)  # index -> {"version", "docs"}
        self.aliases = {a: list(t) for a, t in aliases.items()}
        # cask path -> index config, for every model at 2.0.0 by default
        self.files = configs if configs is not None else {
            f"cask:/gold/digital-dev/elasticsearch/{v}/{m}.json": body(v)
            for m in MODELS for v in ("1.10.0", "2.0.0", "3.0.0")
        }
        self.calls = []
        self.tasks = {}

    def install(self, monkeypatch):
        for name in ("get_state", "get_alias_targets", "get_index_aliases", "index_exists", "has_field",
                     "create_index", "update_aliases", "start_reindex", "wait_for_task", "refresh", "count", "delete_index"):
            monkeypatch.setattr(showcase_es_admin, name, getattr(self, name))
        monkeypatch.setattr(fs, "read", self.read)

    def read(self, path, opts={}):
        if path not in self.files:
            raise FileNotFoundError(path)
        return json.dumps(self.files[path]).encode()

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
        self.calls.append(("create", index, opts.get("meta"), opts.get("body")))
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
        if opts.get("query"):
            major = opts["query"]["bool"]["must_not"][0]["term"]["schemaMajor"]
            return sum(n for m, n in self.indexes[target].get("majors", {}).items() if m != major)
        return self.indexes[target]["docs"]

    def has_field(self, index, field, opts={}):
        return "majors" in self.indexes[index]

    def delete_index(self, index, opts={}):
        self.calls.append(("delete", index))
        return self.indexes.pop(index, None) is not None


def body(version):
    return {"settings": {"analysis": {}}, "mappings": {"properties": {}, "_meta": {"version": version}}}


@pytest.fixture(autouse=True)
def etl_supports_any_major(monkeypatch):
    monkeypatch.setattr(showcase_index, "MAX_SCHEMA_MAJOR", 9)


@pytest.fixture
def opts():
    return {"models": MODELS, "project": "digital-dev"}


def promoted(version="1.0.0", docs=5):
    indexes = {f"{m}-{version}": {"version": version, "docs": docs} for m in MODELS}
    aliases = {f"{m}-write": [f"{m}-{version}"] for m in MODELS}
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
    assert ("create", "item-2.0.0", {"version": "2.0.0"}, body("2.0.0")) in fake.calls


def test_create_indexes_requires_cask_configs(monkeypatch, opts):
    fake = FakeEs(*promoted(), configs={"cask:/gold/digital-dev/elasticsearch/2.0.0/item.json": body("2.0.0")})
    fake.install(monkeypatch)
    with pytest.raises(RuntimeError, match="no index config at cask:/gold/digital-dev/elasticsearch/2.0.0/collection.json"):
        es_schema.create_indexes("2.0.0", opts)
    assert not [c for c in fake.calls if c[0] == "create"]


def test_create_indexes_refuses_config_for_another_version(monkeypatch, opts):
    configs = {f"cask:/gold/digital-dev/elasticsearch/2.0.0/{m}.json": body("1.0.0") for m in MODELS}
    FakeEs(*promoted(), configs=configs).install(monkeypatch)
    with pytest.raises(RuntimeError, match="is schema 1.0.0, not 2.0.0"):
        es_schema.create_indexes("2.0.0", opts)


def test_create_indexes_refuses_major_the_etl_does_not_build(monkeypatch, opts):
    monkeypatch.setattr(showcase_index, "MAX_SCHEMA_MAJOR", 1)
    fake = FakeEs(*promoted())
    fake.install(monkeypatch)
    with pytest.raises(RuntimeError, match="only builds documents for major 1"):
        es_schema.create_indexes("2.0.0", {**opts, "force": True})
    assert not [c for c in fake.calls if c[0] == "create"]


def test_check_migrated_counts_unstamped_and_old_major_docs(monkeypatch, opts):
    indexes = {
        # None counts unstamped docs
        "item-2.0.0": {"version": "2.0.0", "docs": 6, "majors": {2: 3, 1: 2, None: 1}},
        "collection-2.0.0": {"version": "2.0.0", "docs": 1, "majors": {2: 1}},
    }
    FakeEs(indexes, {}).install(monkeypatch)

    result = es_schema.check_migrated("2.0.0", opts)

    assert result["ok"] is False
    assert result["major"] == 2
    assert result["models"] == [
        {"model": "item", "index": "item-2.0.0", "total": 6, "stale": 3},
        {"model": "collection", "index": "collection-2.0.0", "total": 1, "stale": 0},
    ]


def test_check_migrated_skips_unmapped_and_reports_missing(monkeypatch, opts):
    FakeEs({"item-2.0.0": {"version": "2.0.0", "docs": 4}}, {}).install(monkeypatch)

    result = es_schema.check_migrated("2.0.0", opts)

    assert result == {
        "version": "2.0.0", "major": 2, "models": [], "skipped": ["item"],
        "missing": ["collection-2.0.0"], "ok": False,
    }


def test_create_indexes_refuses_older_version(monkeypatch, opts):
    FakeEs(*promoted("1.2.0")).install(monkeypatch)
    with pytest.raises(RuntimeError, match="not newer"):
        es_schema.create_indexes("1.1.9", opts)


def test_create_indexes_compares_numerically(monkeypatch, opts):
    FakeEs(*promoted("1.9.0")).install(monkeypatch)
    assert es_schema.create_indexes("1.10.0", opts)["version"] == "1.10.0"


def test_create_indexes_migrates_from_legacy_index(monkeypatch, opts):
    indexes = {f"{m}-1796318256761": {"version": None, "docs": 5} for m in MODELS}
    aliases = {f"{m}-write": [f"{m}-1796318256761"] for m in MODELS}
    FakeEs(indexes, aliases).install(monkeypatch)
    result = es_schema.create_indexes("2.0.0", opts)
    assert result["indexes"][0]["previousWriteIndex"] == "item-1796318256761"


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

    result = es_schema.set_write_aliases("2.0.0", opts)

    alias_calls = [c for c in fake.calls if c[0] == "aliases"]
    assert len(alias_calls) == 1
    assert result["changed"] is True
    assert result["aliases"][0] == {"alias": "item-write", "index": "item-2.0.0", "previous": ["item-1.0.0"]}
    assert fake.aliases["item-write"] == ["item-2.0.0"]

    assert es_schema.set_write_aliases("2.0.0", opts)["changed"] is False


def test_set_aliases_refuses_missing_targets(monkeypatch, opts):
    FakeEs(*promoted()).install(monkeypatch)
    with pytest.raises(RuntimeError, match="item-2.0.0, collection-2.0.0 don't exist"):
        es_schema.set_write_aliases("2.0.0", opts)


def test_sources_from_version_and_legacy_indexes(opts):
    assert es_schema.sources({**opts, "source_version": "1.0.0", "source_indexes": ["item-123"]}) == {
        "item": "item-123", "collection": "collection-1.0.0",
    }
    with pytest.raises(ValueError, match="doesn't belong"):
        es_schema.sources({**opts, "source_indexes": ["page-1"]})
    with pytest.raises(ValueError, match="required"):
        es_schema.sources(opts)


def migrating():
    indexes, aliases = promoted()
    indexes.update({f"{m}-2.0.0": {"version": "2.0.0", "docs": 0} for m in MODELS})
    for m in MODELS:
        aliases[f"{m}-write"] = [f"{m}-2.0.0"]
    return indexes, aliases


def test_copy_without_wait_returns_tasks(monkeypatch, opts):
    FakeEs(*migrating()).install(monkeypatch)
    result = es_schema.copy({**opts, "source_version": "1.0.0"})
    assert result["completed"] is False
    assert result["copies"][0] == {"model": "item", "source": "item-1.0.0", "dest": "item-2.0.0", "task": "t:item-1.0.0"}


def test_copy_wait_records_results_and_refreshes(monkeypatch, opts):
    fake = FakeEs(*migrating())
    fake.install(monkeypatch)

    result = es_schema.copy({**opts, "source_version": "1.0.0", "wait": True})

    assert result["completed"] is True
    assert result["copies"][0]["created"] == 5
    assert result["copies"][0]["error"] is None
    assert ("refresh", "item-2.0.0") in fake.calls


def test_copy_refuses_when_source_equals_write(monkeypatch, opts):
    FakeEs(*promoted()).install(monkeypatch)
    with pytest.raises(RuntimeError, match="same index"):
        es_schema.copy({**opts, "source_version": "1.0.0"})


def test_compare(monkeypatch, opts):
    fake = FakeEs(*migrating())
    fake.install(monkeypatch)
    src = {**opts, "source_version": "1.0.0"}
    assert es_schema.compare(src)["ok"] is False

    es_schema.copy({**src, "wait": True})
    result = es_schema.compare(src)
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


def test_state_report_shows_write_aliases_then_every_index(monkeypatch, opts):
    indexes, aliases = migrating()
    indexes["item-1796318256761"] = {"version": None, "docs": 18}
    FakeEs(indexes, aliases).install(monkeypatch)

    report = es_schema.state_report(es_schema.state(opts), opts)
    text = "\n".join(report)

    assert report[0] == "Write aliases:"
    item = next(line for line in report if line.strip().startswith("item"))
    assert " ".join(item.split()) == "item write -> item-2.0.0 (v2.0.0, 0 docs)"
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
    assert " ".join(collection.split()) == "collection write -> (none) missing alias"
