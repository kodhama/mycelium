"""The index's revision check, cache, last-good entries and holds (hub plan U14)."""

import fcntl
import json
import math
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from mycelium import index as index_module
from mycelium.clusters import HelperUnavailable
from mycelium.index import HAND_EDITED, HOLD_SECONDS, Change, IndexUnavailable, refresh

FAKE = Path(__file__).parent / "fake_cluster_helper.py"


def slices(index):
    return {name: index.slice(name) for name in index.names()}


def baseline_file(found):
    return found.paths.state / "index" / "baseline.json"


def rewrite_baseline(found, change):
    """Edit baseline.json as data: `change` takes the parsed file and edits it in place."""
    data = json.loads(baseline_file(found).read_text())
    change(data)
    baseline_file(found).write_text(json.dumps(data))


def pending(found):
    return index_module.pending(found.paths)


def at_of(found, seq):
    """The `at` of the pending entry at `seq`, as a consumer that read it would ack it."""
    return {entry.seq: entry.at for entry in pending(found).entries}.get(seq)


def test_unchanged_revisions_read_the_cache_without_rebuilding(tree):
    found = tree("org")
    first = refresh(found.paths, read=found.read)
    second = refresh(found.paths, read=found.read)
    assert first.rebuilt
    assert not second.rebuilt
    assert slices(second.index) == slices(first.index)


def test_wiping_the_cache_rebuilds_the_same_index_and_changes_nothing(tree):
    found = tree("org")
    first = refresh(found.paths, read=found.read)
    shutil.rmtree(found.paths.cache)
    again = refresh(found.paths, read=found.read)
    assert again.rebuilt
    assert again.changes == ()
    assert slices(again.index) == slices(first.index)


def test_the_first_build_reports_every_name_as_added(tree):
    found = tree("internal-reports")
    changes = refresh(found.paths, read=found.read).changes
    assert {change.name for change in changes if change.kind == "added"} == {
        "root-lead",
        "t-dev",
        "t-docs",
        "t-lead",
        "t-qa",
    }


def test_a_park_written_between_two_calls_is_seen_by_the_second(tree):
    found = tree("org")
    assert refresh(found.paths, read=found.read).index.run("ex-engine-lead-427") == "running"
    found.edit("hq/mq/repos/engine", 'run = "running"', 'run = "parked"')
    later = refresh(found.paths, read=found.read)
    assert later.rebuilt
    assert later.index.run("ex-engine-lead-427") == "parked"
    assert later.index.slice("ex-engine-lead-427").stale is None


def test_a_manager_edit_is_reported_as_a_change(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    later = refresh(found.paths, read=found.read)
    assert later.changes == (Change("manager", "t-qa", old="t-dev", new="t-lead"),)
    assert later.index.manager("t-qa") == "t-lead"


def test_a_hand_edit_keeps_the_last_good_entry_marked_stale(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    found.edit("hq/mq", 'mission = "mq-pm work"', 'mission = "changed by hand"', seal=False)

    index = refresh(found.paths, read=found.read).index

    assert HAND_EDITED in index.errors()[found.home("hq/mq")]
    mq_pm = index.slice("mq-pm")
    assert mq_pm.stale is not None and "edited by hand" in mq_pm.stale
    assert mq_pm.mission == "mq-pm work"  # the last good entry, not the edit
    assert mq_pm.manager == "root-lead"
    assert mq_pm.known
    # The clusters it points at are still placed under it, stale through it.
    engine = index.slice("ex-engine-lead-427")
    assert engine.manager == "mq-pm"
    assert engine.stale is not None and "above this one" in engine.stale


def test_a_failing_cluster_keeps_its_agents_routable(tree):
    found = tree("org")
    before = refresh(found.paths, read=found.read).index.names()
    found.toml("hq/mq").write_text("this is not toml = = =\n")
    index = refresh(found.paths, read=found.read).index
    assert index.names() == before
    assert index.holds() == ()
    assert "does not parse" in index.slice("mq-roadmap-assistant").stale


def test_wiping_the_cache_during_a_failure_keeps_the_stale_entries(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    found.edit("hq/mq", 'mission = "mq-pm work"', 'mission = "changed by hand"', seal=False)
    stale = slices(refresh(found.paths, read=found.read).index)
    shutil.rmtree(found.paths.cache)
    again = refresh(found.paths, read=found.read)
    assert slices(again.index) == stale
    assert again.changes == ()


def test_a_failure_with_no_last_good_entry_says_the_manager_is_unknown(tree):
    found = tree("org")
    found.edit("hq/mq", 'mission = "mq-pm work"', 'mission = "changed by hand"', seal=False)
    mq_pm = refresh(found.paths, read=found.read).index.slice("mq-pm")
    assert not mq_pm.known
    assert mq_pm.manager is None
    assert "edited by hand" in mq_pm.stale


def test_deleting_a_checkouts_folder_puts_its_names_on_hold(tree):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    shutil.rmtree(found.root / "hq/mq/repos/engine")

    later = refresh(found.paths, read=found.read, now=2000.0)

    assert "ex-engine-lead-427" not in later.index.names()
    assert later.index.slice("ex-engine-lead-427") is None  # not live, not absent: held
    hold = later.index.hold("ex-engine-lead-427")
    assert hold.manager == "mq-pm"
    assert hold.removed_at == 2000.0
    assert hold.told == ()
    assert not hold.ended(2000.0 + HOLD_SECONDS - 1)
    assert hold.ended(2000.0 + HOLD_SECONDS)
    assert Change("held", "ex-engine-lead-427", old="mq-pm") in later.changes
    assert later.index.errors() == {}


def test_wiping_the_cache_during_a_hold_keeps_the_hold(tree):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    held = refresh(found.paths, read=found.read, now=2000.0).index.holds()
    shutil.rmtree(found.paths.cache)
    again = refresh(found.paths, read=found.read, now=3000.0)
    assert again.index.holds() == held
    assert again.changes == ()


def test_a_name_that_comes_back_leaves_its_hold(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    saved = found.root.parent / "saved-engine"
    shutil.move(found.root / "hq/mq/repos/engine", saved)
    assert refresh(found.paths, read=found.read).index.hold("ex-engine-lead-427")
    shutil.move(saved, found.root / "hq/mq/repos/engine")
    index = refresh(found.paths, read=found.read).index
    assert index.hold("ex-engine-lead-427") is None
    assert index.manager("ex-engine-lead-427") == "mq-pm"


def test_a_moved_checkout_keeps_its_names_and_raises_no_hold(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    shutil.move(found.root / "hq/mq/repos/engine", found.root / "hq/mq/repos/engine-moved")
    with (found.root / "registry").open("a") as registry:
        registry.write("hq/mq/repos/engine-moved\n")  # the old home stays registered
    later = refresh(found.paths, read=found.read)
    assert later.index.holds() == ()
    assert later.index.manager("ex-engine-lead-427") == "mq-pm"
    assert later.index.slice("ex-engine-lead-427").home == found.home("hq/mq/repos/engine-moved")
    assert [change.kind for change in later.changes] == []


def test_a_validation_failure_never_makes_a_name_held(tree):
    found = tree("two-managers")
    found.edit("hq", 'reports_at = ["repos/a"]\n', "", seal=True)  # only root-ops points: valid
    assert refresh(found.paths, read=found.read).index.manager("a-lead") == "root-ops"
    found.edit("hq", 'manager = "@maintainer"', 'manager = "@maintainer"\nreports_at = ["repos/a"]')
    index = refresh(found.paths, read=found.read).index
    assert index.holds() == ()
    assert index.slice("a-lead").manager == "root-ops"  # its last good entry
    assert "two explicit paths" in index.slice("a-lead").stale


def test_an_unavailable_helper_is_raised_not_read_as_an_empty_org(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)

    def broken():
        raise HelperUnavailable("the cluster helper (kodhama-cluster) is not installed")

    with pytest.raises(HelperUnavailable):
        refresh(found.paths, read=broken)


def test_no_clusters_and_no_state_writes_nothing(tree):
    found = tree("org")
    result = refresh(found.paths, read=lambda: [])
    assert result.index.names() == frozenset()
    assert not found.paths.state.exists()
    assert not found.paths.cache.exists()


def test_the_index_files_are_owner_only(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    for path in [found.paths.cache / "index.json", baseline_file(found)]:
        assert path.stat().st_mode & 0o777 == 0o600
    assert (found.paths.state / "index").stat().st_mode & 0o777 == 0o700


def test_a_held_rebuild_lock_never_makes_a_caller_wait_past_its_bound(tree):
    # A hook must finish within its harness's timeout, so a caller that can't
    # get the lock builds the index in memory and writes nothing.
    found = tree("org")
    refresh(found.paths, read=found.read)
    found.edit("hq/mq/repos/engine", 'run = "running"', 'run = "parked"')
    cache = (found.paths.cache / "index.json").read_text()
    queued = pending(found)
    descriptor = os.open(found.paths.state / "index" / "lock", os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        result = refresh(found.paths, read=found.read, lock_wait=0.2)
        waited = time.monotonic() - started
    finally:
        os.close(descriptor)
    assert waited < 2
    assert result.index.run("ex-engine-lead-427") == "parked"
    assert result.changes == ()  # the holder of the lock reports them
    assert (found.paths.cache / "index.json").read_text() == cache
    assert pending(found) == queued  # T14: nothing appended without the lock


def test_a_hand_edit_with_no_last_good_entry_doesnt_fail_the_clusters_around_it(tree):
    found = tree("org")
    found.edit("hq/mq", 'mission = "mq-pm work"', 'mission = "changed by hand"', seal=False)
    index = refresh(found.paths, read=found.read).index
    assert list(index.errors()) == [found.home("hq/mq")]
    assert index.slice("root-lead").known
    assert index.slice("root-lead").stale is None
    engine = index.slice("ex-engine-lead-427")
    assert engine.manager == "mq-pm"
    assert engine.stale is not None and "above this one" in engine.stale


def test_an_unreadable_cluster_with_no_last_good_entry_leaves_the_rest_stale_not_wrong(tree):
    found = tree("org")
    found.toml("hq/mq").write_text("this is not toml = = =\n")
    index = refresh(found.paths, read=found.read).index
    assert list(index.errors()) == [found.home("hq/mq")]
    assert index.slice("root-lead").known
    assert any("can't be checked" in w for w in index.slice("hq-dashboard").warnings)
    engine = index.slice("ex-engine-lead-427")
    assert engine.manager is None
    assert engine.stale is not None and "can't be read" in engine.stale


def test_a_crash_while_writing_never_loses_a_hold(tree, monkeypatch):
    found = tree("org")
    refresh(found.paths, read=found.read)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    real = failing_write(monkeypatch, lambda path: path.name == "baseline.json")
    with pytest.raises(IndexUnavailable, match="killed"):
        refresh(found.paths, read=found.read)
    monkeypatch.setattr(index_module, "_write", real)
    assert refresh(found.paths, read=found.read).index.hold("ex-engine-lead-427").manager == "mq-pm"


def test_one_cluster_registered_under_two_paths_counts_once(tree):
    found = tree("internal-reports")
    os.symlink(found.root / "hq/team", found.root / "team-alias")
    with (found.root / "registry").open("a") as registry:
        registry.write("team-alias\n")
    index = refresh(found.paths, read=found.read).index
    assert index.errors() == {}
    assert index.manager("t-lead") == "root-lead"


def test_a_damaged_cache_or_snapshot_is_rebuilt_from_the_clusters(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    (found.paths.cache / "index.json").write_text("[]")
    for path in (found.paths.state / "index" / "last-good").glob("*.json"):
        path.write_text('{"format": 1, "home": "x"}')
    index = refresh(found.paths, read=found.read).index
    assert index.manager("mq-pm") == "root-lead"


def test_a_snapshot_that_isnt_text_is_damaged_and_rebuilt(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    for path in (found.paths.state / "index" / "last-good").glob("*.json"):
        path.write_bytes(b"\xff\xfe not utf-8")
    (found.paths.cache / "index.json").unlink()
    index = refresh(found.paths, read=found.read).index
    assert index.manager("mq-pm") == "root-lead"


def test_a_snapshot_that_is_gone_when_read_is_skipped(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    folder = found.paths.state / "index" / "last-good"
    (folder / "dangling.json").symlink_to(folder / "nowhere.json")
    (found.paths.cache / "index.json").unlink()
    index = refresh(found.paths, read=found.read).index
    assert index.manager("mq-pm") == "root-lead"


def test_damaged_hold_records_are_reported_never_dropped(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    rewrite_baseline(found, lambda data: data.update(holds=[{}]))
    with pytest.raises(IndexUnavailable, match="baseline.json"):
        refresh(found.paths, read=found.read)


def test_a_symlink_below_the_xdg_folder_is_refused(tree):
    found = tree("org")
    elsewhere = found.root.parent / "elsewhere"
    elsewhere.mkdir()
    found.paths.state.parent.mkdir(parents=True)
    os.symlink(elsewhere, found.paths.state)
    with pytest.raises(IndexUnavailable, match="symlink"):
        refresh(found.paths, read=found.read)
    assert list(elsewhere.iterdir()) == []


def test_records_read_before_a_newer_rebuild_never_overwrite_it(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)

    def read_then_lose_the_race():
        old = found.read()
        shutil.rmtree(found.root / "hq/mq/repos/engine")
        refresh(found.paths, read=found.read)  # another process, reading later
        return old

    late = refresh(found.paths, read=read_then_lose_the_race)
    assert not late.rebuilt
    assert late.index.hold("ex-engine-lead-427") is not None
    again = refresh(found.paths, read=found.read)
    assert again.index.hold("ex-engine-lead-427") is not None
    assert again.changes == ()


def test_a_new_reason_for_an_unreadable_cluster_is_shown(tree):
    found = tree("org")
    found.toml("hq/mq").write_text("this is not toml = = =\n")
    first = refresh(found.paths, read=found.read).index.errors()[found.home("hq/mq")]
    found.toml("hq/mq").write_text("schema = 9\n")
    second = refresh(found.paths, read=found.read).index.errors()[found.home("hq/mq")]
    assert first != second
    assert "schema" in second[0]


# Review round 1 (lead's review of da79b49, GRO-48 comment 42b48dd8).


def snapshot_bytes(found, relative):
    name = index_module._snapshot_name(found.home(relative))
    return (found.paths.state / "index" / "last-good" / name).read_bytes()


def test_a_graph_error_above_keeps_the_clusters_below_where_they_were_marked_stale(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    before = snapshot_bytes(found, "hq/mq")
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')  # sealed, so not a hand edit
    result = refresh(found.paths, read=found.read)
    assert found.home("hq") in result.index.errors()
    pm = result.index.slice("mq-pm")
    assert (pm.manager, pm.known, pm.orphan) == ("root-lead", True, False)
    assert pm.stale is not None and "above" in pm.stale
    assert result.index.slice("ex-engine-lead-427").stale is not None
    assert snapshot_bytes(found, "hq/mq") == before
    assert [change for change in result.changes if change.kind == "manager"] == []
    found.edit("hq", 'reports_at = ["mqq"]', 'reports_at = ["mq"]')
    fixed = refresh(found.paths, read=found.read)
    assert fixed.index.errors() == {}
    assert fixed.index.slice("mq-pm").stale is None
    assert fixed.changes == ()


def test_a_graph_error_with_no_last_good_marks_what_it_may_place_stale(tree):
    found = tree("org")
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')
    pm = refresh(found.paths, read=found.read).index.slice("mq-pm")
    assert pm.orphan
    assert pm.stale is not None  # it may sit below the failing cluster: never plain "no manager"


def test_names_known_only_as_unknown_are_held_when_they_leave(tree):
    found = tree("org")
    found.edit("hq/mq/repos/engine", 'mission = "ex-engine-lead work"', 'mission = "x"', seal=False)
    first = refresh(found.paths, read=found.read, now=1000.0)
    assert not first.index.slice("ex-engine-lead-427").known
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    later = refresh(found.paths, read=found.read, now=2000.0)
    hold = later.index.hold("ex-engine-lead-427")
    assert hold is not None and hold.manager is None
    assert Change("held", "ex-engine-lead-427", old_known=False) in later.changes


def test_a_held_name_that_returns_unknown_keeps_its_last_known_manager(tree):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    saved = found.root.parent / "saved"
    shutil.move(found.root / "hq/mq/repos/engine", saved)
    refresh(found.paths, read=found.read, now=2000.0)
    shutil.move(saved, found.root / "hq/mq/repos/engine")
    found.edit("hq/mq/repos/engine", 'mission = "ex-engine-lead work"', 'mission = "x"', seal=False)
    back = refresh(found.paths, read=found.read, now=3000.0)
    assert back.index.hold("ex-engine-lead-427") is None
    assert not back.index.slice("ex-engine-lead-427").known
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    gone = refresh(found.paths, read=found.read, now=4000.0)
    hold = gone.index.hold("ex-engine-lead-427")
    assert hold is not None and hold.manager == "mq-pm"


def test_unknown_names_are_added_once_and_a_wipe_adds_nothing(tree):
    found = tree("org")
    found.edit("hq/mq", 'mission = "mq-pm work"', 'mission = "changed by hand"', seal=False)
    first = refresh(found.paths, read=found.read)
    assert Change("added", "mq-pm", new_known=False) in first.changes
    found.edit("hq/mq/repos/engine", 'run = "running"', 'run = "parked"')
    second = refresh(found.paths, read=found.read)
    assert second.rebuilt
    assert [change for change in second.changes if change.name == "mq-pm"] == []
    shutil.rmtree(found.paths.cache)
    third = refresh(found.paths, read=found.read)
    assert third.rebuilt and third.changes == ()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes through any mode")
def test_an_unwritable_state_folder_is_reported_and_nothing_is_written(tree):
    found = tree("org")
    found.paths.state.mkdir(parents=True)
    found.paths.state.chmod(0o500)
    try:
        with pytest.raises(IndexUnavailable):
            refresh(found.paths, read=found.read)
    finally:
        found.paths.state.chmod(0o700)
    assert list(found.paths.state.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes through any mode")
def test_an_unwritable_cache_folder_is_reported_before_state_changes(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    holds = baseline_file(found).read_bytes()
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    found.paths.cache.chmod(0o500)
    try:
        with pytest.raises(IndexUnavailable):
            refresh(found.paths, read=found.read)
    finally:
        found.paths.cache.chmod(0o700)
    assert baseline_file(found).read_bytes() == holds


@pytest.mark.parametrize("key", ["cwd", "reports_at", "exclude"])
def test_a_nul_in_a_path_fails_only_its_own_cluster(tree, key):
    found = tree("org")
    records = found.read()
    mq = next(i for i, record in enumerate(records) if record.home == found.home("hq/mq"))
    declaration = dict(records[mq].declaration)
    agents = [dict(agent) for agent in declaration["agent"]]
    agents[0][key] = "a\x00b" if key == "cwd" else ["a\x00b"]
    declaration["agent"] = agents
    records[mq] = replace(records[mq], declaration=declaration)
    index = refresh(found.paths, read=lambda: records).index
    assert list(index.errors()) == [found.home("hq/mq")]
    assert "mq-pm" in index.names()
    assert index.slice("root-lead").stale is None


def test_a_cluster_registered_between_two_calls_is_routable_on_the_second(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    toml = found.toml("newcomer")
    toml.parent.mkdir(parents=True)
    toml.write_text(
        'schema = 1\n\n[[agent]]\nname = "new-lead"\nmanager = ""\nmission = "new work"\n'
    )
    subprocess.run([sys.executable, str(FAKE), "seal", str(toml)], check=True)
    with (found.root / "registry").open("a") as registry:
        registry.write("newcomer\n")
    result = refresh(found.paths, read=found.read)
    found_slice = result.index.slice("new-lead")
    assert found_slice is not None and found_slice.known and found_slice.orphan
    assert found_slice.stale is None
    assert Change("added", "new-lead") in result.changes


# Floor review of the round-1 fix (a2d7eb7).


def seal(found, relative):
    subprocess.run([sys.executable, str(FAKE), "seal", str(found.toml(relative))], check=True)


def test_a_cluster_a_rejected_declaration_lands_an_error_on_falls_back_and_fails(tree):
    # Fallbacks only grow: no cluster that fell back is cleared again (lead's ruling on
    # the third floor review). Failing for a neighbour's conflict is the known cost.
    found = tree("org")
    found.edit("hq/mq", 'reports_at = ["repos/*"]', 'reports_at = ["repos/engine"]')
    refresh(found.paths, read=found.read)
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mq", "mqq", "mq/repos/engine"]')
    result = refresh(found.paths, read=found.read)
    assert set(result.index.errors()) == {found.home("hq"), found.home("hq/mq/repos/engine")}
    engine = result.index.slice("ex-engine-lead-427")
    assert (engine.manager, engine.known) == ("mq-pm", True)
    assert engine.stale == "; ".join(result.index.errors()[found.home("hq/mq/repos/engine")])


def test_a_child_with_no_last_good_keeps_its_place_below_a_fallback(tree):
    found = tree("org")
    found.edit("hq/mq", 'reports_at = ["repos/*"]', 'reports_at = ["repos/engine"]')
    registry = found.root / "registry"
    registry.write_text("hq\nhq/mq\nhq/mq/repos/scratch\n")
    refresh(found.paths, read=found.read)
    registry.write_text("hq\nhq/mq\nhq/mq/repos/engine\nhq/mq/repos/scratch\n")
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mq", "mqq", "mq/repos/engine"]')
    engine = refresh(found.paths, read=found.read).index.slice("ex-engine-lead-427")
    assert (engine.manager, engine.known) == ("mq-pm", True)


def test_a_manager_change_made_while_stale_is_reported_once_current(tree):
    found = tree("org")
    with found.toml("hq/mq/repos/engine").open("a") as handle:
        handle.write('\n[[agent]]\nname = "eng-dev"\nmanager = "ex-engine-lead"\nmission = "d"\n')
    seal(found, "hq/mq/repos/engine")
    refresh(found.paths, read=found.read)
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')
    found.edit("hq/mq/repos/engine", 'manager = "ex-engine-lead"', 'manager = ""')
    during = refresh(found.paths, read=found.read)
    assert [change for change in during.changes if change.kind == "manager"] == []
    found.edit("hq", 'reports_at = ["mqq"]', 'reports_at = ["mq"]')
    fixed = refresh(found.paths, read=found.read)
    assert Change("manager", "eng-dev-427", old="ex-engine-lead-427", new="mq-pm") in fixed.changes


def test_a_swept_hold_doesnt_come_back_from_a_frozen_snapshot(tree):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')
    text = found.toml("hq/mq").read_text()
    start = text.index('[[agent]]\nname = "mq-roadmap-assistant"')
    found.toml("hq/mq").write_text(text[:start] + text[text.index("[[link]]", start) :])
    seal(found, "hq/mq")
    assert refresh(found.paths, read=found.read, now=2000.0).index.hold("mq-roadmap-assistant")
    rewrite_baseline(found, lambda data: data.update(holds=[]))  # what sweep does at the end
    found.edit("hq/mq/repos/engine", 'mission = "ex-engine-lead work"', 'mission = "y"')
    later = refresh(found.paths, read=found.read, now=900000.0)
    assert later.index.hold("mq-roadmap-assistant") is None
    assert later.changes == ()


def test_a_stale_cluster_with_no_last_good_gets_none_from_the_stale_view(tree):
    found = tree("org")
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')
    refresh(found.paths, read=found.read)
    folder = found.paths.state / "index" / "last-good"
    names = {path.name for path in folder.glob("*.json")}
    assert index_module._snapshot_name(found.home("hq/mq")) not in names


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through any mode")
def test_an_unreadable_state_folder_is_reported(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    folder = found.paths.state / "index"
    folder.chmod(0)
    try:
        with pytest.raises(IndexUnavailable):
            refresh(found.paths, read=lambda: [])
    finally:
        folder.chmod(0o700)


# Second floor review (5ab6494).


def _crossed(tmp_path, extras):
    """X points at W now, W pointed at X when last good, and W now holds a root head."""
    from mycelium.topology import CLUSTER_FILE, Declared

    root = tmp_path / f"crossed-{extras}"

    def home(name):
        path = root / name / CLUSTER_FILE
        path.parent.mkdir(parents=True)
        path.write_text("")
        return os.path.realpath(root / name)

    x, w = home("a-x"), home("b-w")
    current = {
        x: Declared(x, None, {"agent": [{"name": "x-lead", "reports_at": ["../b-w"]}]}),
        w: Declared(w, None, {"agent": [{"name": "w-lead", "manager": "@maintainer"}]}),
    }
    snapshots = {
        x: {"suffix": None, "declaration": {"agent": [{"name": "x-lead"}]}},
        w: {
            "suffix": None,
            "declaration": {"agent": [{"name": "w-lead", "reports_at": ["../a-x"]}]},
        },
    }
    for number in range(extras):
        other = home(f"c-{number}")
        agents = [{"name": f"e{number}", "manager": "@maintainer"}]
        current[other] = Declared(other, None, {"agent": agents})
    failing: dict = {}
    index_module._build([(each, None) for each in current], current, snapshots, failing)
    return {os.path.basename(each): reasons for each, reasons in failing.items()}


def test_the_fallback_settles_the_same_whatever_else_is_registered(tmp_path):
    results = [_crossed(tmp_path, extras) for extras in range(4)]
    assert all(result == results[0] for result in results)
    assert results[0], "a crossed pair of declarations fails somewhere"
    for reasons in results[0].values():
        assert reasons and not any("last good ones" in reason for reason in reasons)


def test_a_name_back_from_a_hold_while_stale_is_added_once_with_one_manager(tree):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    refresh(found.paths, read=found.read, now=2000.0)  # held under mq-pm
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')
    with found.toml("hq/mq").open("a") as handle:
        handle.write(
            '\n[[agent]]\nname = "new-boss"\nmanager = "mq-pm"\nmission = "boss"\n'
            '\n[[agent]]\nname = "ex-engine-lead-427"\nmanager = "new-boss"\nmission = "back"\n'
        )
    seal(found, "hq/mq")
    back = refresh(found.paths, read=found.read, now=3000.0)
    added = [change for change in back.changes if change.name == "ex-engine-lead-427"]
    assert added == [Change("added", "ex-engine-lead-427", new="new-boss")]
    found.edit("hq", 'reports_at = ["mqq"]', 'reports_at = ["mq"]')
    fixed = refresh(found.paths, read=found.read, now=4000.0)
    assert [change for change in fixed.changes if change.name == "ex-engine-lead-427"] == []


def test_a_manager_learned_while_stale_is_reported_once_current(tree):
    found = tree("org")
    found.edit("hq/mq/repos/engine", 'mission = "ex-engine-lead work"', 'mission = "x"', seal=False)
    refresh(found.paths, read=found.read)  # published as unknown
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')
    seal(found, "hq/mq/repos/engine")
    during = refresh(found.paths, read=found.read)
    assert [change for change in during.changes if change.name == "ex-engine-lead-427"] == []
    found.edit("hq", 'reports_at = ["mqq"]', 'reports_at = ["mq"]')
    fixed = refresh(found.paths, read=found.read)
    expected = Change("manager", "ex-engine-lead-427", new="mq-pm", old_known=False)
    assert expected in fixed.changes


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through any mode")
def test_an_unreadable_last_good_folder_is_reported(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    folder = found.paths.state / "index" / "last-good"
    found.edit("hq/mq", 'mission = "mq-pm work"', 'mission = "by hand"', seal=False)
    folder.chmod(0o300)
    try:
        with pytest.raises(IndexUnavailable):
            refresh(found.paths, read=found.read)
    finally:
        folder.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through any mode")
def test_an_unreadable_snapshot_is_reported_and_kept(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    path = (
        found.paths.state / "index" / "last-good" / index_module._snapshot_name(found.home("hq/mq"))
    )
    found.edit("hq/mq", 'mission = "mq-pm work"', 'mission = "by hand"', seal=False)
    path.chmod(0)
    try:
        with pytest.raises(IndexUnavailable):
            refresh(found.paths, read=found.read)
    finally:
        path.chmod(0o600)
    assert path.exists()


# Third floor review (42af0d6).


def _plain(tmp_path, *names):
    from mycelium.paths import Paths
    from mycelium.topology import CLUSTER_FILE

    homes = []
    for name in names:
        path = tmp_path / name / CLUSTER_FILE
        path.parent.mkdir(parents=True)
        path.write_text("")
        homes.append(os.path.realpath(tmp_path / name))
    paths = Paths(tmp_path / "state", tmp_path / "data", tmp_path / "cache", tmp_path / "x")
    return paths, homes


def _records(*pairs):
    from mycelium.clusters import ClusterRecord

    return lambda: [ClusterRecord(home, "ok", None, repr(d), repr(d), None, d) for home, d in pairs]


def _agents(*agents):
    return {
        "agent": [
            dict(zip(("name", "manager", "reports_at"), each, strict=False)) for each in agents
        ]
    }


def test_a_clash_between_two_clusters_that_fall_back_is_reported_on_both(tmp_path):
    paths, (a, b) = _plain(tmp_path, "a", "b")
    refresh(
        paths,
        read=_records(
            (a, _agents(("a-lead", "@maintainer"))), (b, _agents(("b-lead", "@maintainer")))
        ),
    )
    a2 = _agents(("a-lead", "@maintainer"), ("dup", "a-lead"))
    b2 = _agents(("b-lead", "@maintainer"), ("dup", "b-lead"))
    errors = refresh(paths, read=_records((a, a2), (b, b2))).index.errors()
    assert set(errors) == {a, b}
    assert all(any("dup" in reason for reason in errors[home]) for home in (a, b))


def test_a_cluster_below_one_that_fell_back_for_a_clash_is_stale_through_it(tmp_path):
    paths, (h, c, y) = _plain(tmp_path, "h", "c", "y")
    head = ("h-lead", "@maintainer")
    h1 = _agents(head, ("boss1", "h-lead", ["../c"]), ("boss2", "h-lead"), ("dup", "h-lead"))
    h2 = _agents(head, ("boss1", "h-lead"), ("boss2", "h-lead", ["../c"]), ("dup", "h-lead"))
    c1 = {"agent": [{"name": "c-lead"}]}
    y1 = _agents(("y-lead", "@maintainer"))
    y2 = _agents(("y-lead", "@maintainer"), ("dup", "y-lead"))
    refresh(paths, read=_records((h, h1), (c, c1), (y, y1)))
    index = refresh(paths, read=_records((h, h2), (c, c1), (y, y2))).index
    lead = index.slice("c-lead")
    assert c not in index.errors()
    assert lead.manager == "boss1" and "above" in lead.stale


def test_a_fallback_lists_each_reason_once(tmp_path):
    paths, homes = _plain(tmp_path, "a", "b", "c")
    refresh(
        paths,
        read=_records(
            *((h, _agents((f"{n}-lead", "@maintainer"))) for h, n in zip(homes, "abc", strict=True))
        ),
    )
    clash = [
        (h, _agents((f"{n}-lead", "@maintainer"), ("dup", f"{n}-lead")))
        for h, n in zip(homes, "abc", strict=True)
    ]
    errors = refresh(paths, read=_records(*clash)).index.errors()
    assert set(errors) == set(homes)
    assert all(len(set(reasons)) == len(reasons) for reasons in errors.values())


@pytest.mark.parametrize("name", ["baseline.json", "holds.json", "published.json"])
def test_a_state_file_that_isnt_text_is_reported_as_damaged(tree, name):
    found = tree("org")
    refresh(found.paths, read=found.read)
    if name != "baseline.json":  # a legacy file is read only when there is no baseline
        baseline_file(found).unlink()
    (found.paths.state / "index" / name).write_bytes(b"\xff\xfe not utf-8")
    (found.paths.cache / "index.json").unlink()
    with pytest.raises(IndexUnavailable, match="damaged"):
        refresh(found.paths, read=found.read)


# Lead's review of ad26051 (round 2, GRO-48 comment 2142f2fa).

UNREADABLE = "this is not toml = = =\n"


def test_a_cluster_seen_only_through_a_failing_parent_keeps_its_names_when_unreadable(tree):
    found = tree("org")
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')  # mq never gets a snapshot
    first = refresh(found.paths, read=found.read, now=1000.0).index.slice("mq-pm")
    found.toml("hq/mq").write_text(UNREADABLE)
    later = refresh(found.paths, read=found.read, now=2000.0)
    pm = later.index.slice("mq-pm")
    assert "mq-roadmap-assistant" in later.index.names()
    assert pm is not None and not pm.known and pm.manager is None
    assert pm.stale is not None and (pm.run, pm.mission) == (first.run, first.mission)
    assert later.index.hold("mq-pm") is None
    assert later.changes == ()


def test_a_name_added_while_stale_stays_routable_when_its_cluster_falls_back(tree):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)  # every cluster has a snapshot
    found.edit("hq", 'mission = "root-lead work"', 'mission = "x"', seal=False)
    agent = 'mission = "mq-roadmap-assistant work"\n'
    new = '\n[[agent]]\nname = "mq-new"\nrole = "grove:assistant"\nmanager = "mq-pm"\n'
    found.edit("hq/mq", agent, agent + new + 'run = "running"\nmission = "mq-new work"\n')
    added = refresh(found.paths, read=found.read, now=2000.0)
    assert "mq-new" in added.index.names()  # published, but mq's snapshot predates it
    found.toml("hq/mq").write_text(UNREADABLE)
    later = refresh(found.paths, read=found.read, now=3000.0)
    assert "mq-new" in later.index.names()
    assert later.index.slice("mq-new").stale is not None
    assert later.index.hold("mq-new") is None
    assert not [change for change in later.changes if change.kind == "held"]


def test_a_stale_slice_with_no_manager_reads_as_unknown(tree):
    found = tree("org")
    found.edit("hq", 'reports_at = ["mq"]', 'reports_at = ["mqq"]')
    pm = refresh(found.paths, read=found.read).index.slice("mq-pm")
    assert pm.stale is not None and pm.manager is None
    assert not pm.known


def test_damaged_published_names_are_reported_on_a_cache_hit(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    rewrite_baseline(found, lambda data: data.update(names=[]))
    with pytest.raises(IndexUnavailable, match="baseline.json"):
        refresh(found.paths, read=found.read)


def test_a_missing_published_list_with_snapshots_reports_no_snapshot_name_as_added(tree):
    # B16, ruled in U4c (docs/decisions/org-index.md): with the published names missing, the
    # last-good snapshots stand in for it, so names in unchanged snapshots are not added.
    found = tree("org")
    first = refresh(found.paths, read=found.read)
    assert any((found.paths.state / "index" / "last-good").iterdir())
    baseline_file(found).unlink()
    found.edit("hq/mq/repos/engine", 'run = "running"', 'run = "parked"')
    again = refresh(found.paths, read=found.read)
    assert again.rebuilt
    assert [change for change in again.changes if change.kind == "added"] == []
    assert set(again.index.names()) == set(first.index.names())
    assert baseline_file(found).exists()


# GRO-71: a durable outbox of rebuild changes (hub plan 2026-11-25-gro-71-index-outbox.md).

TEAM_NAMES = {"root-lead", "t-dev", "t-docs", "t-lead", "t-qa"}


def failing_write(monkeypatch, fails):
    """Make `_write` raise for every path `fails` picks, as a crash would."""
    real = index_module._write

    def write(path, data, **options):
        if fails(path):
            raise OSError("killed")
        real(path, data, **options)

    monkeypatch.setattr(index_module, "_write", write)
    return real


def the_commit(path):
    # published.json too, so the B14 and B15 tests fail for their own reason on the
    # code before GRO-71, which wrote the hold and the names as two files.
    return path.name in ("baseline.json", "published.json")


def changes_of(found):
    return [entry.change for entry in pending(found).entries]


def test_b14_a_name_that_left_is_reported_after_a_failed_commit(tree, monkeypatch):
    # Also pins B06: a write that fails before the commit, then a retry that recovers it.
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    real = failing_write(monkeypatch, the_commit)
    with pytest.raises(IndexUnavailable, match="killed"):
        refresh(found.paths, read=found.read, now=2000.0)
    monkeypatch.setattr(index_module, "_write", real)
    retry = refresh(found.paths, read=found.read, now=3000.0)
    held = Change("held", "ex-engine-lead-427", old="mq-pm")
    assert held in retry.changes
    assert changes_of(found).count(held) == 1


def test_b15_a_held_name_back_unknown_keeps_its_manager_after_a_failed_commit(tree, monkeypatch):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    saved = found.root.parent / "saved"
    shutil.move(found.root / "hq/mq/repos/engine", saved)
    refresh(found.paths, read=found.read, now=2000.0)  # held under mq-pm
    shutil.move(saved, found.root / "hq/mq/repos/engine")
    found.edit("hq/mq/repos/engine", 'mission = "ex-engine-lead work"', 'mission = "x"', seal=False)
    real = failing_write(monkeypatch, the_commit)
    with pytest.raises(IndexUnavailable, match="killed"):
        refresh(found.paths, read=found.read, now=3000.0)
    monkeypatch.setattr(index_module, "_write", real)
    retry = refresh(found.paths, read=found.read, now=4000.0)
    added = Change("added", "ex-engine-lead-427", new="mq-pm")
    assert added in retry.changes
    assert added in changes_of(found)


@pytest.mark.parametrize("where", ["snapshot", "cache"])
def test_b07_b09_a_write_after_the_commit_fails_and_the_changes_wait(tree, monkeypatch, where):
    # T3 (a snapshot) and T4 (the cache): the commit holds the changes, and the retry adds none.
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    first = pending(found)
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    cache = found.paths.cache / "index.json"
    real = failing_write(
        monkeypatch,
        lambda path: path.parent.name == "last-good" if where == "snapshot" else path == cache,
    )
    with pytest.raises(IndexUnavailable, match="killed"):
        refresh(found.paths, read=found.read)
    monkeypatch.setattr(index_module, "_write", real)
    moved = Change("manager", "t-qa", old="t-dev", new="t-lead")
    assert changes_of(found)[len(first.entries) :] == [moved]
    retry = refresh(found.paths, read=found.read)
    assert retry.changes == ()  # B09: the change is in the outbox, not lost
    assert changes_of(found)[len(first.entries) :] == [moved]


def test_b08_changes_a_caller_ignores_stay_in_the_outbox(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)  # the caller drops Refresh.changes
    queued = pending(found)
    assert {change.name for change in changes_of(found)} == TEAM_NAMES
    assert not refresh(found.paths, read=found.read).rebuilt
    shutil.rmtree(found.paths.cache)
    assert refresh(found.paths, read=found.read).rebuilt
    assert pending(found) == queued


def test_a_crash_before_the_drain_gives_back_the_same_entries(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read, now=1000.0)
    before = pending(found)
    shutil.rmtree(found.paths.cache)  # a new process, nothing acked
    refresh(found.paths, read=found.read, now=2000.0)
    after = pending(found)
    assert [(entry.seq, entry.at, entry.change) for entry in after.entries] == [
        (entry.seq, entry.at, entry.change) for entry in before.entries
    ]
    assert [entry.seq for entry in after.entries] == [1, 2, 3, 4, 5]


def test_draining_twice_loses_nothing_and_seqs_only_grow(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    assert pending(found) == pending(found)
    assert index_module.ack(found.paths, 3, at_of(found, 3))
    written = baseline_file(found).read_bytes()
    assert index_module.ack(found.paths, 3, at_of(found, 3))  # a no-op that writes nothing
    assert index_module.ack(found.paths, 1, at_of(found, 1))
    assert baseline_file(found).read_bytes() == written
    assert [entry.seq for entry in pending(found).entries] == [4, 5]
    assert pending(found).lost == 0
    original = found.toml("hq/team").read_text()
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    refresh(found.paths, read=found.read)
    assert [entry.seq for entry in pending(found).entries] == [4, 5, 6]
    with pytest.raises(ValueError):
        index_module.ack(found.paths, 7, at_of(found, 7))
    assert index_module.ack(found.paths, 6, at_of(found, 6))
    assert pending(found).entries == ()
    found.toml("hq/team").write_text(original)  # sealed as it was
    refresh(found.paths, read=found.read)
    assert [entry.seq for entry in pending(found).entries] == [7]  # never reused


def test_an_ack_that_cant_take_the_lock_changes_nothing(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    written = baseline_file(found).read_bytes()
    descriptor = os.open(found.paths.state / "index" / "lock", os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        assert index_module.ack(found.paths, 2, at_of(found, 2), lock_wait=0.1) is False
    finally:
        os.close(descriptor)
    assert baseline_file(found).read_bytes() == written


def test_the_outbox_drops_its_oldest_past_the_limit_and_says_so(tree, monkeypatch):
    monkeypatch.setattr(index_module, "OUTBOX_LIMIT", 3)
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    queued = pending(found)
    assert [entry.seq for entry in queued.entries] == [3, 4, 5]
    assert queued.lost == 2


def legacy_state(found):
    """Turn the state into what a build before GRO-71 wrote: holds.json and published.json."""
    data = json.loads(baseline_file(found).read_text())
    folder = found.paths.state / "index"
    (folder / "holds.json").write_text(json.dumps({"format": 1, "holds": data["holds"]}))
    (folder / "published.json").write_text(json.dumps({"format": 1, "names": data["names"]}))
    baseline_file(found).unlink()
    shutil.rmtree(found.paths.cache)
    return folder


def test_legacy_state_is_read_then_replaced_by_the_baseline(tree, monkeypatch):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    refresh(found.paths, read=found.read, now=2000.0)
    folder = legacy_state(found)
    legacy = {name: (folder / name).read_bytes() for name in ("holds.json", "published.json")}
    real = failing_write(monkeypatch, lambda path: path.name == "baseline.json")
    with pytest.raises(IndexUnavailable, match="killed"):
        refresh(found.paths, read=found.read, now=3000.0)
    assert {name: (folder / name).read_bytes() for name in legacy} == legacy
    monkeypatch.setattr(index_module, "_write", real)
    result = refresh(found.paths, read=found.read, now=3000.0)
    assert result.index.hold("ex-engine-lead-427").manager == "mq-pm"
    assert result.changes == ()
    assert baseline_file(found).exists()
    assert not any((folder / name).exists() for name in legacy)


def test_a_stale_legacy_file_beside_the_baseline_is_ignored_then_deleted(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    stale = found.paths.state / "index" / "holds.json"
    ghost = {"name": "ghost", "removed_at": 1.0, "manager": None, "told": []}
    stale.write_text(json.dumps({"format": 1, "holds": [ghost]}))
    assert refresh(found.paths, read=found.read).index.hold("ghost") is None
    shutil.rmtree(found.paths.cache)
    assert refresh(found.paths, read=found.read).index.hold("ghost") is None
    assert not stale.exists()


@pytest.mark.parametrize("removed_at", [math.nan, math.inf, True, 10**400])
def test_a_hold_with_a_removal_time_that_isnt_finite_is_damaged(tree, removed_at):
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    refresh(found.paths, read=found.read, now=2000.0)

    def damage(data):
        data["holds"][0]["removed_at"] = removed_at

    rewrite_baseline(found, damage)
    with pytest.raises(IndexUnavailable, match="ex-engine-lead-427"):
        refresh(found.paths, read=found.read)  # a cache hit


def _damage_entry(data):
    data["outbox"]["entries"][0]["change"]["kind"] = "gone"


@pytest.mark.parametrize(
    "damage",
    [
        _damage_entry,
        lambda data: data["outbox"]["entries"][0].update(at=math.nan),
        lambda data: data.update(format=3),
    ],
)
def test_a_damaged_outbox_or_an_unknown_format_is_reported_on_a_cache_hit(tree, damage):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    rewrite_baseline(found, damage)
    with pytest.raises(IndexUnavailable, match="baseline.json"):
        refresh(found.paths, read=found.read)
    with pytest.raises(IndexUnavailable, match="baseline.json"):
        pending(found)


def test_a_failed_cache_write_never_leaves_a_stale_cache_behind(tree, monkeypatch):
    # A cache hit matches on the key alone, so a cache older than the
    # commit would hide the change back to its key.
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    saved = found.root.parent / "saved"
    shutil.move(found.root / "hq/mq/repos/engine", saved)
    cache = found.paths.cache / "index.json"
    real = failing_write(monkeypatch, lambda path: path == cache)
    with pytest.raises(IndexUnavailable, match="killed"):
        refresh(found.paths, read=found.read, now=2000.0)
    monkeypatch.setattr(index_module, "_write", real)
    shutil.move(saved, found.root / "hq/mq/repos/engine")  # back to the earlier key
    back = refresh(found.paths, read=found.read, now=3000.0)
    assert back.rebuilt
    changes = changes_of(found)
    assert Change("held", "ex-engine-lead-427", old="mq-pm") in changes
    assert changes[-1] == Change("added", "ex-engine-lead-427", new="mq-pm")


def test_the_outbox_header_starts_clean_and_damage_to_it_is_reported(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    queued = pending(found)
    assert (queued.next, queued.acked, queued.lost) == (6, 0, 0)
    assert [entry.seq for entry in queued.entries] == [1, 2, 3, 4, 5]
    original = baseline_file(found).read_text()

    def swap(data):
        entries = data["outbox"]["entries"]
        entries[0], entries[1] = entries[1], entries[0]

    for damage in (
        lambda data: data["outbox"].update(next=0),
        lambda data: data["outbox"].update(acked=6),
        lambda data: data["outbox"].update(next=True),
        lambda data: data["outbox"]["entries"][0].update(seq=6),
        lambda data: data["outbox"]["entries"].pop(2),  # a hole in the middle
        lambda data: data["outbox"]["entries"].pop(),  # the last seq given out is missing
        swap,
    ):
        baseline_file(found).write_text(original)
        rewrite_baseline(found, damage)
        with pytest.raises(IndexUnavailable, match="baseline.json"):
            pending(found)


def test_b13_a_race_winner_that_dies_leaves_its_changes_in_the_outbox(tree):
    found = tree("internal-reports")

    def read_while_another_process_wins():
        records = found.read()
        refresh(found.paths, read=found.read)  # the winner commits, then dies unreported
        return records

    loser = refresh(found.paths, read=read_while_another_process_wins)
    assert loser.changes == ()
    names = [change.name for change in changes_of(found)]
    assert sorted(names) == sorted(TEAM_NAMES)


def test_a_non_finite_number_in_a_declaration_fails_only_its_own_cluster(tmp_path):
    paths, (a, b) = _plain(tmp_path, "a", "b")
    good_a, good_b = _agents(("a-lead", "@maintainer")), _agents(("b-lead", "@maintainer"))
    refresh(paths, read=_records((a, good_a), (b, good_b)))
    nan_a = {**good_a, "extra": [{"deep": [1.0, math.nan]}]}
    index = refresh(paths, read=_records((a, nan_a), (b, good_b))).index
    assert list(index.errors()) == [a]
    assert "finite" in index.errors()[a][0]
    assert index.slice("a-lead").stale is not None and index.slice("a-lead").known
    assert index.slice("b-lead").stale is None
    for path in [*paths.state.rglob("*.json"), *paths.cache.rglob("*.json")]:
        assert "NaN" not in path.read_text()


def test_the_cache_is_deleted_before_the_commit_gone_or_not(tree):
    # OB2: a cache already gone is fine; one that can't be deleted stops the commit.
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    cache = found.paths.cache / "index.json"
    cache.unlink()
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    refresh(found.paths, read=found.read)
    assert changes_of(found)[-1] == Change("manager", "t-qa", old="t-dev", new="t-lead")
    written = baseline_file(found).read_bytes()
    cache.unlink()
    cache.mkdir()  # can't be unlinked
    (cache / "keep").write_text("")
    found.edit("hq/team", 'manager = "t-lead"', 'manager = "t-dev"')
    with pytest.raises(IndexUnavailable):
        refresh(found.paths, read=found.read)
    assert baseline_file(found).read_bytes() == written


def test_a_reader_that_misses_the_legacy_files_reads_the_new_baseline(tree, monkeypatch):
    # A reader without the lock finds no baseline.json, and the migrating writer commits
    # it and deletes the legacy files before the reader gets to them.
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    refresh(found.paths, read=found.read, now=2000.0)
    committed = baseline_file(found).read_bytes()
    legacy_state(found)
    files = index_module._Files(found.paths)
    real = index_module._Files._legacy_holds

    def migrated_meanwhile(self):
        baseline_file(found).write_bytes(committed)
        self.drop_legacy()
        return real(self)

    monkeypatch.setattr(index_module._Files, "_legacy_holds", migrated_meanwhile)
    state = files.baseline()
    assert state.holds["ex-engine-lead-427"].manager == "mq-pm"
    assert state.published is not None


def test_b10_a_waiter_reuses_the_winners_rebuild_and_reports_nothing_twice(tree, monkeypatch):
    found = tree("internal-reports")
    real = index_module._Files.locked
    winner = []

    def another_process_wins_first(self, wait):
        if not winner:  # between the waiter's cache check and its lock
            winner.append(None)
            winner[0] = refresh(found.paths, read=found.read)
        return real(self, wait)

    monkeypatch.setattr(index_module._Files, "locked", another_process_wins_first)
    waiter = refresh(found.paths, read=found.read)
    assert {change.name for change in winner[0].changes} == TEAM_NAMES
    assert not waiter.rebuilt and waiter.changes == ()
    assert sorted(change.name for change in changes_of(found)) == sorted(TEAM_NAMES)


def test_an_older_answer_never_undoes_a_commit_whose_cache_was_lost(tree, monkeypatch):
    # The winner commits, then dies before writing the cache; a waiter that read the
    # helper before it must not rebuild the old org over the committed baseline.
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)

    def read_then_lose_to_a_winner_that_dies():
        old = found.read()
        shutil.rmtree(found.root / "hq/mq/repos/engine")
        real = failing_write(monkeypatch, lambda path: path.name == "index.json")
        with pytest.raises(IndexUnavailable, match="killed"):
            refresh(found.paths, read=found.read, now=2000.0)
        monkeypatch.setattr(index_module, "_write", real)
        return old

    late = refresh(found.paths, read=read_then_lose_to_a_winner_that_dies, now=3000.0)
    assert late.changes == ()
    kinds = [change.kind for change in changes_of(found) if change.name == "ex-engine-lead-427"]
    assert kinds == ["added", "held"]  # no spurious "added" back
    assert refresh(found.paths, read=found.read).index.hold("ex-engine-lead-427") is not None


def test_an_ack_rereads_the_baseline_under_the_lock(tree, monkeypatch):
    # A rebuild that commits between ack's first read and its lock must not be undone.
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    real = index_module._Files.locked
    rebuilt = []

    def a_rebuild_commits_first(self, wait):
        if not rebuilt:
            rebuilt.append(True)
            found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
            refresh(found.paths, read=found.read)
        return real(self, wait)

    at = at_of(found, 5)
    monkeypatch.setattr(index_module._Files, "locked", a_rebuild_commits_first)
    assert index_module.ack(found.paths, 5, at)
    assert changes_of(found) == [Change("manager", "t-qa", old="t-dev", new="t-lead")]


def test_a_read_at_left_in_the_future_by_a_clock_step_never_blocks_a_commit(tree):
    # The clock ran fast at the last commit and was then set back; the cache is gone.
    found = tree("org")
    refresh(found.paths, read=found.read, now=1000.0)
    rewrite_baseline(found, lambda data: data.update(read_at=time.time() + 365 * 24 * 3600))
    shutil.rmtree(found.paths.cache)
    shutil.rmtree(found.root / "hq/mq/repos/engine")
    refresh(found.paths, read=found.read, now=2000.0)
    assert Change("held", "ex-engine-lead-427", old="mq-pm") in changes_of(found)
    assert json.loads(baseline_file(found).read_text())["read_at"] < time.time()


@pytest.mark.parametrize("read_at", ["missing", math.nan, True, "soon"])
def test_a_missing_read_at_is_none_and_a_damaged_one_is_reported(tree, read_at):
    found = tree("org")
    refresh(found.paths, read=found.read)

    def damage(data):
        if read_at == "missing":
            del data["read_at"]
        else:
            data["read_at"] = read_at

    rewrite_baseline(found, damage)
    if read_at == "missing":
        assert refresh(found.paths, read=found.read).index.names()
    else:
        with pytest.raises(IndexUnavailable, match="baseline.json"):
            refresh(found.paths, read=found.read)


# GRO-86 and GRO-90: index follow-ups (hub plan 2026-12-10-gro-86-index-follow-ups.md).


def test_write_refuses_a_non_finite_number_and_leaves_the_file_as_it_was(tmp_path):
    folder = tmp_path.resolve()
    target = folder / "data.json"
    target.write_text('{"kept": 1}')
    with pytest.raises(IndexUnavailable, match="can't be written"):
        index_module._write(target, {"value": math.nan})
    assert target.read_text() == '{"kept": 1}'
    assert [path.name for path in folder.iterdir()] == ["data.json"]  # no temporary left


def test_an_ack_whose_commit_fails_changes_nothing(tree, monkeypatch):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    before = pending(found)
    failing_write(monkeypatch, lambda path: path.name == "baseline.json")
    with pytest.raises(IndexUnavailable, match="killed"):
        index_module.ack(found.paths, 3, at_of(found, 3))
    assert pending(found) == before


@pytest.mark.parametrize(
    ("field", "value"),
    [("name", 7), ("old", 7), ("new", ["t-lead"]), ("old_known", None), ("new_known", "yes")],
)
def test_a_change_with_a_field_of_the_wrong_type_is_reported(tree, field, value):
    # An unknown kind is pinned by _damage_entry above.
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    rewrite_baseline(
        found, lambda data: data["outbox"]["entries"][0]["change"].update({field: value})
    )
    with pytest.raises(IndexUnavailable, match="baseline.json"):
        pending(found)


class Clock:
    """Stands in for the index's `time` module: a wall clock the test sets."""

    def __init__(self, now):
        self.now = now
        self.monotonic = time.monotonic
        self.sleep = time.sleep

    def time(self):
        return self.now


def test_a_cache_stamped_in_the_future_never_holds_a_refresh(tree):
    # The clock ran fast when the cache was written, then was set back (GRO-86 Code 1).
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    cache = found.paths.cache / "index.json"
    data = json.loads(cache.read_text())
    data["read_at"] = time.time() + 365 * 24 * 3600
    cache.write_text(json.dumps(data))
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    later = refresh(found.paths, read=found.read)
    assert later.rebuilt
    assert later.index.manager("t-qa") == "t-lead"


def test_a_cache_stamped_at_the_waiters_own_reading_is_not_taken(tree, monkeypatch):
    # The lower bound stays strict: a cache read when the waiter read orders nothing.
    clock = Clock(5000.0)
    monkeypatch.setattr(index_module, "time", clock)
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    later = refresh(found.paths, read=found.read)
    assert later.rebuilt
    assert later.index.manager("t-qa") == "t-lead"


def test_the_older_answer_window_the_cache_bound_opens_heals_at_the_next_refresh(tree, monkeypatch):
    # D1 (a): a winner commits and writes its cache while a waiter holds an older
    # reading, and the clock is then set back below the winner's stamp. The waiter
    # can't take that cache, so it commits its older view; the next refresh undoes it.
    clock = Clock(10000.0)
    monkeypatch.setattr(index_module, "time", clock)
    found = tree("org")
    refresh(found.paths, read=found.read)

    def read_then_lose_to_a_winner_then_step_back():
        old = found.read()
        clock.now = 20000.0
        shutil.rmtree(found.root / "hq/mq/repos/engine")
        refresh(found.paths, read=found.read)  # the winner: commits, writes its cache
        clock.now = 15000.0  # set back below the winner's stamp
        return old

    late = refresh(found.paths, read=read_then_lose_to_a_winner_then_step_back)
    assert late.rebuilt
    assert late.index.hold("ex-engine-lead-427") is None  # the older view, committed
    healed = refresh(found.paths, read=found.read)
    hold = healed.index.hold("ex-engine-lead-427")
    assert (hold.removed_at, hold.told) == (15000.0, ())  # re-made from the set-back clock
    queued = pending(found)
    engine = [
        entry.change.kind for entry in queued.entries if entry.change.name == "ex-engine-lead-427"
    ]
    assert engine == ["added", "held", "added", "held"]
    assert [entry.seq for entry in queued.entries] == list(range(1, queued.next))


# D5 (b): an ack names the entry it read by its `at`, so a stale ack is refused.


def test_entries_from_two_refreshes_carry_distinct_times(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    refresh(found.paths, read=found.read)
    first, last = pending(found).entries[0], pending(found).entries[-1]
    assert first.at < last.at  # `at` is each refresh's own clock reading


def test_an_ack_from_before_a_lost_baseline_is_refused(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read, now=1000.0)
    read = at_of(found, 1)
    baseline_file(found).unlink()
    shutil.rmtree(found.paths.cache)
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    refresh(found.paths, read=found.read, now=2000.0)  # seqs start again at 1
    regrown = pending(found)
    assert [entry.seq for entry in regrown.entries] == [1]
    with pytest.raises(index_module.StaleAck):  # a ValueError, as ack always raised
        index_module.ack(found.paths, 1, read)
    assert issubclass(index_module.StaleAck, ValueError)
    with pytest.raises(index_module.StaleAck):  # past the last seq: stale, not a misuse
        index_module.ack(found.paths, 3, read)
    assert pending(found) == regrown


def test_an_ack_from_before_a_reverted_baseline_is_refused(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read, now=1000.0)
    older = baseline_file(found).read_bytes()
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    refresh(found.paths, read=found.read, now=2000.0)
    read = at_of(found, 6)
    baseline_file(found).write_bytes(older)  # power loss: the older copy comes back
    shutil.rmtree(found.paths.cache)
    refresh(found.paths, read=found.read, now=3000.0)  # seq 6 again, a new entry
    regrown = pending(found)
    assert regrown.entries[-1].seq == 6 and regrown.entries[-1].at == 3000.0
    with pytest.raises(index_module.StaleAck):
        index_module.ack(found.paths, 6, read)
    assert pending(found) == regrown


def test_an_ack_of_an_entry_the_limit_dropped_is_refused(tree, monkeypatch):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    read = at_of(found, 2)
    monkeypatch.setattr(index_module, "OUTBOX_LIMIT", 3)
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    refresh(found.paths, read=found.read)
    assert [entry.seq for entry in pending(found).entries] == [4, 5, 6]
    with pytest.raises(index_module.StaleAck):
        index_module.ack(found.paths, 2, read)
    assert pending(found).lost == 3  # re-read: it counts seq 1 and 2, already read, too


def test_an_ack_refused_under_the_lock_commits_nothing(tree, monkeypatch):
    # The baseline is lost and regrown between ack's first read and its lock.
    found = tree("internal-reports")
    refresh(found.paths, read=found.read, now=1000.0)
    read = at_of(found, 3)
    real = index_module._Files.locked
    lost = []

    def the_baseline_is_lost_first(self, wait):
        if not lost:
            lost.append(True)
            baseline_file(found).unlink()
            shutil.rmtree(found.paths.cache)
            found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
            refresh(found.paths, read=found.read, now=2000.0)
        return real(self, wait)

    monkeypatch.setattr(index_module._Files, "locked", the_baseline_is_lost_first)
    with pytest.raises(index_module.StaleAck):
        index_module.ack(found.paths, 3, read)
    assert changes_of(found) == [Change("manager", "t-qa", old="t-dev", new="t-lead")]


def test_an_ack_at_or_below_acked_is_a_no_op_whatever_its_time(tree):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    assert index_module.ack(found.paths, 3, at_of(found, 3))
    written = baseline_file(found).read_bytes()
    assert index_module.ack(found.paths, 2, 12345.0)  # drops nothing, so nothing to refuse
    assert baseline_file(found).read_bytes() == written


# D2 (a): baseline.json is fsynced around its replace, and the cache folder before it.


def sync_log(found, monkeypatch, fail=None):
    """Record each fsync (by what it synced) and each replace, in order.

    `fail` names a step that raises OSError instead: "file" or "state folder"."""
    log = []
    real_fsync, real_replace = os.fsync, os.replace
    folders = {
        "state folder": found.paths.state / "index",
        "cache folder": found.paths.cache,
    }

    def what(descriptor):
        stat = os.fstat(descriptor)
        for name, folder in folders.items():
            if folder.exists() and os.path.samestat(os.stat(folder), stat):
                return name
        return "file"

    def fsync(descriptor):
        step = what(descriptor)
        if step == "cache folder":
            step += " (cache gone)" if not (found.paths.cache / "index.json").exists() else ""
        log.append(("fsync", step))
        if fail is not None and step.startswith(fail):
            raise OSError("fsync failed")
        real_fsync(descriptor)

    def replace(source, target):
        log.append(("replace", Path(target).name))
        real_replace(source, target)

    monkeypatch.setattr(index_module.os, "fsync", fsync)
    monkeypatch.setattr(index_module.os, "replace", replace)
    return log


def test_a_rebuild_syncs_the_cache_deletion_then_the_baseline_around_its_replace(tree, monkeypatch):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    log = sync_log(found, monkeypatch)
    refresh(found.paths, read=found.read)
    assert log[:4] == [
        ("fsync", "cache folder (cache gone)"),
        ("fsync", "file"),
        ("replace", "baseline.json"),
        ("fsync", "state folder"),
    ]
    assert [step for step in log[4:] if step[0] == "fsync"] == []  # snapshots, cache: none
    assert log[-1] == ("replace", "index.json")


def test_an_ack_syncs_the_baseline_around_its_replace(tree, monkeypatch):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    log = sync_log(found, monkeypatch)
    index_module.ack(found.paths, 2, at_of(found, 2))
    assert log == [("fsync", "file"), ("replace", "baseline.json"), ("fsync", "state folder")]


def test_an_fsync_that_fails_before_the_replace_changes_nothing(tree, monkeypatch):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    written = baseline_file(found).read_bytes()
    found.edit("hq/team", 'manager = "t-dev"', 'manager = "t-lead"')
    sync_log(found, monkeypatch, fail="file")
    with pytest.raises(IndexUnavailable, match="fsync failed"):
        refresh(found.paths, read=found.read)
    assert baseline_file(found).read_bytes() == written


def test_a_folder_fsync_that_fails_after_the_replace_says_so_and_a_retry_is_a_no_op(
    tree, monkeypatch
):
    found = tree("internal-reports")
    refresh(found.paths, read=found.read)
    at = at_of(found, 2)
    sync_log(found, monkeypatch, fail="state folder")
    with pytest.raises(IndexUnavailable, match="replaced"):
        index_module.ack(found.paths, 2, at)
    assert [entry.seq for entry in pending(found).entries] == [3, 4, 5]  # visible, unsynced
    written = baseline_file(found).read_bytes()
    assert index_module.ack(found.paths, 2, at)
    assert baseline_file(found).read_bytes() == written


# GRO-90 and D4 (a): the index reads none of its files through a symlink.


def move_out(found, path):
    """Move `path` outside the tree and leave a symlink to it in its place."""
    target = found.root.parent / f"moved-{path.name}"
    shutil.move(path, target)
    os.symlink(target, path)
    return target


def test_a_symlinked_baseline_is_refused_and_left_as_it_is(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    target = move_out(found, baseline_file(found))
    written = target.read_bytes()
    with pytest.raises(IndexUnavailable, match="symlink"):
        pending(found)
    shutil.rmtree(found.paths.cache)
    with pytest.raises(IndexUnavailable, match="symlink"):
        refresh(found.paths, read=found.read)
    assert baseline_file(found).is_symlink()
    assert target.read_bytes() == written


@pytest.mark.parametrize("name", ["holds.json", "published.json"])
def test_a_symlinked_legacy_file_is_refused(tree, name):
    found = tree("org")
    refresh(found.paths, read=found.read)
    folder = legacy_state(found)
    move_out(found, folder / name)
    with pytest.raises(IndexUnavailable, match="symlink"):
        pending(found)


def test_a_symlinked_state_folder_is_refused_on_read(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    move_out(found, found.paths.state / "index")
    with pytest.raises(IndexUnavailable, match="symlink"):
        pending(found)


def test_a_symlinked_last_good_folder_is_refused(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    target = move_out(found, found.paths.state / "index" / "last-good")
    held = sorted(path.name for path in target.iterdir())
    (found.paths.cache / "index.json").unlink()  # else the cache answers first
    descriptor = os.open(found.paths.state / "index" / "lock", os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX)  # a reader without the lock builds in memory
    try:
        with pytest.raises(IndexUnavailable, match="symlink"):
            refresh(found.paths, read=found.read, lock_wait=0.1)
    finally:
        os.close(descriptor)
    assert sorted(path.name for path in target.iterdir()) == held


def test_a_symlinked_cache_is_never_served_and_is_replaced(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    cache = found.paths.cache / "index.json"
    target = move_out(found, cache)  # a cache that matches the current answer
    written = target.read_bytes()
    assert refresh(found.paths, read=found.read).rebuilt
    assert not cache.is_symlink() and cache.exists()
    assert target.read_bytes() == written


def test_a_symlinked_cache_folder_is_refused_and_left_as_it_is(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    target = move_out(found, found.paths.cache)  # its index.json matches the current answer
    written = (target / "index.json").read_bytes()
    with pytest.raises(IndexUnavailable, match="symlink"):
        refresh(found.paths, read=found.read)
    assert (target / "index.json").read_bytes() == written


def test_a_symlink_loop_in_the_state_folder_is_refused_on_reads(tree):
    found = tree("org")
    found.paths.state.mkdir(parents=True, exist_ok=True)
    loop = found.paths.state / "index"
    os.symlink(loop, loop)  # resolve() raises RuntimeError here on Python 3.11
    with pytest.raises(IndexUnavailable, match="symlink"):
        index_module.pending(found.paths)


def test_a_symlinked_snapshot_is_skipped_and_replaced(tree):
    found = tree("org")
    refresh(found.paths, read=found.read)
    snapshot = sorted((found.paths.state / "index" / "last-good").glob("*.json"))[0]
    target = move_out(found, snapshot)
    written = target.read_bytes()
    (found.paths.cache / "index.json").unlink()
    index = refresh(found.paths, read=found.read).index
    assert index.manager("mq-pm") == "root-lead"
    assert not snapshot.is_symlink()
    assert target.read_bytes() == written
