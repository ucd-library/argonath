from datetime import datetime, timezone

import pytest

from digtk.models import cask_changes

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
KEY = "bronze/preservica/haeger"
COLLECTION_ROOT = "cask:/bronze/preservica/haeger"
TREE = "/bronze/preservica/haeger/latest/tree"


def _event(eid, path, created=NOW, operation="file.write", resource_type="file", details=None):
    return {
        "audit_log_id": eid, "created": created, "operation": operation,
        "resource_type": resource_type, "resource_path": path, "details": details or {},
    }


@pytest.fixture
def cask(monkeypatch):
    """Fake registry, audit log, CaskFS and gold records."""
    state = {"events": [], "exists": {COLLECTION_ROOT}, "gold": {}, "arks": set(), "reads": []}
    monkeypatch.setattr(
        cask_changes.collection_model, "list_active_collections",
        lambda source_type=None, opts={}: [{"name": "haeger", "group_name": "preservica"}],
    )
    monkeypatch.setattr(cask_changes.collection_model, "items_root", lambda name, group, opts={}: f"cask:{TREE}")
    monkeypatch.setattr(cask_changes.collection_model, "list_item_arks", lambda name, opts={}: sorted(state["arks"]))

    def read_events(after, opts={}):
        state["reads"].append((after, opts.get("prefixes")))
        return [e for e in state["events"] if e["audit_log_id"] > after]
    monkeypatch.setattr(cask_changes.cask_audit, "read_events", read_events)
    monkeypatch.setattr(cask_changes.fs, "exists", lambda path: path in state["exists"])

    def read_gold(location, opts={}):
        if location.item_path in state["gold"]:
            return {"@id": state["gold"][location.item_path]}
        raise FileNotFoundError(location.item_path)
    monkeypatch.setattr(cask_changes.item_record, "read", read_gold)
    return state


def _gold_path(item_path):
    return f"cask:/gold/digital-dev/collections/haeger/{item_path}/item.jsonld.json"


def _changes(cursor={"after": 0, "done": {}}, **opts):
    return cask_changes.changes(cursor, opts)


def test_target_for_maps_paths_to_items_and_collection_files():
    roots = [{"key": KEY, "items_root": TREE, "collection_files": [f"{TREE}/metadata.json", f"{TREE}/identifiers.json"]}]

    assert cask_changes.target_for(f"{TREE}/foo/Preservation/p1.tif", "file", roots) == {
        "kind": "item", "key": KEY, "folder": f"{TREE}/foo", "rel": "Preservation/p1.tif",
    }
    assert cask_changes.target_for(f"{TREE}/foo", "directory", roots)["folder"] == f"{TREE}/foo"
    assert cask_changes.target_for(f"{TREE}/metadata.json", "file", roots) == {"kind": "collection", "key": KEY}
    assert cask_changes.target_for(f"{TREE}/stray.txt", "file", roots) is None
    assert cask_changes.target_for("/bronze/preservica/haeger/latest/by-ref/x/entity.json", "file", roots) is None


def test_target_for_ignores_os_clutter_files():
    roots = [{"key": KEY, "items_root": TREE, "collection_files": []}]

    assert cask_changes.target_for(f"{TREE}/foo/Access/Thumbs.db", "file", roots) is None
    assert cask_changes.target_for(f"{TREE}/foo/Access/.DS_Store", "file", roots) is None
    assert cask_changes.target_for(f"{TREE}/foo/Access/foo.lnk", "file", roots) is None
    assert cask_changes.target_for(f"{TREE}/foo/Access/page.tif", "file", roots)["folder"] == f"{TREE}/foo"


def test_reads_with_items_root_and_collection_file_prefixes(cask):
    _changes()

    assert cask["reads"][0] == (0, [f"{TREE}/", f"{TREE}/identifiers.json", f"{TREE}/metadata.json"])


def test_a_new_item_is_processed(cask):
    cask["events"] = [_event(1, f"{TREE}/new", resource_type="directory"), _event(2, f"{TREE}/new/Preservation/p1.tif")]
    cask["exists"].add(f"cask:{TREE}/new")

    result = _changes()

    assert result["process"] == [f"{TREE}/new"]
    assert result["cleanup"] == {}
    assert result["cursor"] == {"after": 2, "done": {}}


def test_a_metadata_edit_is_reindexed(cask):
    cask["events"] = [_event(5, f"{TREE}/foo/metadata.json"), _event(6, f"{TREE}/foo/photo.tif.jsonld.json")]
    cask["exists"].update({f"cask:{TREE}/foo", _gold_path("tree/foo")})

    result = _changes()

    assert result["reindex"] == {KEY: [f"{TREE}/foo"]}
    assert result["process"] == []


def test_a_metadata_edit_without_a_gold_record_is_processed(cask):
    cask["events"] = [_event(5, f"{TREE}/foo/metadata.json")]
    cask["exists"].add(f"cask:{TREE}/foo")

    assert _changes()["process"] == [f"{TREE}/foo"]


def test_a_binary_change_is_processed(cask):
    cask["events"] = [_event(5, f"{TREE}/foo/metadata.json"), _event(6, f"{TREE}/foo/Preservation/p2.tif")]
    cask["exists"].update({f"cask:{TREE}/foo", _gold_path("tree/foo")})

    assert _changes()["process"] == [f"{TREE}/foo"]


def test_a_deleted_item_is_deleted_by_its_gold_ark(cask):
    cask["events"] = [
        _event(7, f"{TREE}/gone/p1.tif", operation="file.delete"),
        _event(8, f"{TREE}/gone", operation="directory.delete", resource_type="directory"),
    ]
    cask["gold"]["tree/gone"] = "ark:/87293/gone"

    result = _changes()

    assert result["delete"] == {KEY: ["ark:/87293/gone"]}
    assert result["cleanup"] == {KEY: [f"{TREE}/gone"]}


def test_a_deleted_item_never_indexed_is_skipped(cask):
    cask["events"] = [_event(7, f"{TREE}/gone", operation="directory.delete", resource_type="directory")]

    result = _changes()

    assert result["delete"] == {}
    assert result["skipped"] == [{"folder": f"{TREE}/gone", "reason": "deleted, never indexed"}]
    assert result["cleanup"] == {KEY: [f"{TREE}/gone"]}


def test_a_renamed_item_is_processed_at_its_new_path_and_not_deleted(cask):
    cask["events"] = [_event(
        9, f"{TREE}/new-name", operation="directory.move", resource_type="directory",
        details={"fromPath": f"{TREE}/old-name", "toPath": f"{TREE}/new-name"},
    )]
    cask["exists"].add(f"cask:{TREE}/new-name")
    cask["gold"]["tree/old-name"] = "ark:/87293/same"
    cask["arks"].add("ark:/87293/same")

    result = _changes()

    assert result["process"] == [f"{TREE}/new-name"]
    assert result["delete"] == {}
    assert result["skipped"] == [{"folder": f"{TREE}/old-name", "reason": "ark still in the collection"}]
    assert result["cleanup"] == {KEY: [f"{TREE}/old-name"]}


def test_a_collection_file_edit_marks_the_collection(cask):
    cask["events"] = [_event(3, f"{TREE}/metadata.json")]

    result = _changes()

    assert result["collections"] == [KEY]
    assert result["process"] == []


def test_a_deleted_collection_is_removed_not_cleaned_up(cask):
    cask["events"] = [
        _event(7, f"{TREE}/a/p1.tif", operation="file.delete"),
        _event(8, f"{TREE}/b", operation="directory.delete", resource_type="directory"),
    ]
    cask["exists"].discard(COLLECTION_ROOT)
    cask["gold"]["tree/a"] = "ark:/87293/a"

    result = _changes()

    assert result["removed"] == [KEY]
    for name in ("process", "skipped", "collections"):
        assert result[name] == []
    for name in ("reindex", "delete", "cleanup"):
        assert result[name] == {}
    assert result["cursor"] == {"after": 8, "done": {}}


def test_a_deleted_collection_file_edit_does_not_mark_the_collection(cask):
    cask["events"] = [_event(3, f"{TREE}/metadata.json", operation="file.delete")]
    cask["exists"].discard(COLLECTION_ROOT)

    result = _changes()

    assert result["collections"] == []
    assert result["removed"] == [KEY]


def test_a_removed_collection_is_reported_once(cask):
    cask["events"] = [_event(7, f"{TREE}/a", operation="directory.delete", resource_type="directory")]
    cask["exists"].discard(COLLECTION_ROOT)

    first = _changes()
    second = _changes(first["cursor"])

    assert first["removed"] == [KEY]
    assert second["removed"] == []


def test_a_just_written_item_is_acted_on_right_away(cask):
    cask["events"] = [
        _event(10, f"{TREE}/done/metadata.json"),
        _event(11, f"{TREE}/busy/p1.tif", created=NOW),
        _event(12, f"{TREE}/busy/p2.tif", created=NOW),
    ]
    cask["exists"].update({f"cask:{TREE}/done", f"cask:{TREE}/busy", _gold_path("tree/done")})

    result = _changes()

    assert result["reindex"] == {KEY: [f"{TREE}/done"]}
    assert result["process"] == [f"{TREE}/busy"]
    assert "deferred" not in result
    assert result["cursor"] == {"after": 12, "done": {}}


def test_done_items_are_not_acted_on_twice(cask):
    cask["events"] = [_event(10, f"{TREE}/a/metadata.json"), _event(11, f"{TREE}/b/p1.tif")]
    cask["exists"].update({f"cask:{TREE}/a", f"cask:{TREE}/b", _gold_path("tree/a")})

    first = _changes({"after": 9, "done": {}})
    second = _changes(first["cursor"])

    assert first["reindex"] == {KEY: [f"{TREE}/a"]}
    assert first["process"] == [f"{TREE}/b"]
    assert first["cursor"] == {"after": 11, "done": {}}
    assert second["reindex"] == {}
    assert second["process"] == []

    # a group already done past the cursor
    third = _changes({"after": 9, "done": {f"{TREE}/b": 11}})

    assert third["process"] == []
    assert third["reindex"] == {KEY: [f"{TREE}/a"]}


def test_nothing_new_keeps_the_cursor(cask):
    assert _changes({"after": 50, "done": {}})["cursor"] == {"after": 50, "done": {}}


def test_start_cursor_uses_the_newest_event(monkeypatch):
    monkeypatch.setattr(cask_changes.cask_audit, "max_event_id", lambda opts={}: 77)

    assert cask_changes.start_cursor() == {"after": 77, "done": {}}


def test_a_held_collection_waits_and_holds_the_cursor(cask):
    cask["events"] = [_event(10, f"{TREE}/a/p1.tif"), _event(11, f"{TREE}/b/p1.tif")]
    cask["exists"].update({f"cask:{TREE}/a", f"cask:{TREE}/b"})

    held = _changes({"after": 9, "done": {}}, hold={KEY})
    released = _changes(held["cursor"])

    assert held["process"] == []
    assert held["held"] == [KEY]
    assert held["cursor"] == {"after": 9, "done": {}}
    assert released["process"] == [f"{TREE}/a", f"{TREE}/b"]
    assert released["held"] == []


def test_a_held_collection_does_not_block_others(cask, monkeypatch):
    other_key, other_tree = "bronze/preservica/other", "/bronze/preservica/other/latest/tree"
    monkeypatch.setattr(
        cask_changes.collection_model, "list_active_collections",
        lambda source_type=None, opts={}: [
            {"name": "haeger", "group_name": "preservica"}, {"name": "other", "group_name": "preservica"},
        ],
    )
    monkeypatch.setattr(
        cask_changes.collection_model, "items_root",
        lambda name, group, opts={}: f"cask:/bronze/{group}/{name}/latest/tree",
    )
    cask["events"] = [_event(10, f"{TREE}/a/p1.tif"), _event(11, f"{other_tree}/x/p1.tif")]
    cask["exists"].update({
        f"cask:{TREE}/a", f"cask:{other_tree}/x", "cask:/bronze/preservica/other",
    })

    first = _changes({"after": 9, "done": {}}, hold={KEY})
    second = _changes(first["cursor"], hold={KEY})
    released = _changes(second["cursor"])

    assert first["process"] == [f"{other_tree}/x"]
    assert first["held"] == [KEY]
    assert first["cursor"] == {"after": 9, "done": {f"{other_tree}/x": 11}}
    assert second["process"] == []
    assert released["process"] == [f"{TREE}/a"]
    assert other_key not in released["held"]
