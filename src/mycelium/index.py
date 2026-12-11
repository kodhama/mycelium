"""The org index: each session's org slice, checked for freshness before every
decision (hub plan U14; KTD1, KTD7, KTD18).

`refresh` runs the helper's `read --json` once. When every cluster's revision
matches the cached index, it reads the cache; otherwise it rebuilds. The
index lives in the XDG cache and can be wiped at any time. What a wipe must
not lose lives in state (R28):

- **last-good snapshots**, one per cluster that validated, so a cluster that
  later fails keeps its last good entry, marked stale (KTD18);
- **hold records** for names that left every cluster, with their last-known
  manager, kept 7 days (KTD7). Ending a hold is `sweep`'s job, not this one's;
- **the published names**: every name the last rebuild made routable, with
  its last-known manager and its own fields, so a name leaves into a hold
  whether or not its manager was ever known, a cluster that fails keeps every
  name it had even with no last good entry, and a cache wipe reports nothing
  as added;
- **the outbox**: every change a rebuild made, kept until a consumer acks it
  (`pending`, `ack`), so a change survives a failed write after the commit, a
  caller that dies, and one that ignores what `refresh` returns (GRO-71).

The holds, the published names and the outbox are one file, `baseline.json`,
replaced whole, so they commit together or not at all.

A validation failure never makes a name gone; a registered home that is gone,
or holds no cluster.toml, does.
"""

import errno
import fcntl
import hashlib
import json
import math
import os
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from mycelium import clusters
from mycelium.paths import Paths
from mycelium.topology import Declared, Slice, build, unknown

HOLD_SECONDS = 7 * 24 * 60 * 60
# How long a caller waits for another process's rebuild before building in
# memory: a hook must finish within its harness's timeout.
LOCK_WAIT_SECONDS = 1.0
FORMAT = 1  # of the cache and snapshot files, and of the legacy hold and published files
BASELINE_FORMAT = 2  # of baseline.json: holds, published names and the outbox
# The outbox drops its oldest entries past this, and says how many in `lost`.
OUTBOX_LIMIT = 1000  # at least 1: `Outbox.appended` keeps the last OUTBOX_LIMIT
CHANGE_KINDS = ("added", "held", "manager")

HAND_EDITED = (
    "cluster.toml was edited by hand: its revision doesn't match its content."
    " Adopt it through the cluster helper"
)


class IndexUnavailable(Exception):
    """The index's own files can't be used: damaged hold, published-name or
    outbox records, a folder that can't be made or written, or a symlink where
    mycelium's state or cache folder should be."""


class StaleAck(ValueError):
    """An ack of an entry the outbox no longer holds as the consumer read it."""


@dataclass(frozen=True)
class Hold:
    """A name that left every cluster (KTD7)."""

    name: str
    removed_at: float
    manager: str | None
    """The last-known manager, from the graph before the name was removed."""
    told: tuple[str, ...] = ()

    def ended(self, now: float) -> bool:
        return now >= self.removed_at + HOLD_SECONDS

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "removed_at": self.removed_at,
            "manager": self.manager,
            "told": list(self.told),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Hold":
        name, removed_at, manager, told = (
            data["name"],
            data["removed_at"],
            data["manager"],
            data["told"],
        )
        if not isinstance(name, str):
            raise ValueError("a hold needs a name")
        if not _is_finite(removed_at):
            raise ValueError(f"the hold on {name} has a removal time that isn't a finite number")
        if manager is not None and not isinstance(manager, str):
            raise ValueError(f"the hold on {name} has a manager that isn't a name")
        if not isinstance(told, list) or not all(isinstance(item, str) for item in told):
            raise ValueError(f"the hold on {name} has a told list that isn't names")
        return cls(name, float(removed_at), manager, tuple(told))


@dataclass(frozen=True)
class Change:
    """What a rebuild changed, for the org events U6 emits."""

    kind: str
    """`added`, `held` or `manager`."""
    name: str
    old: str | None = None
    new: str | None = None
    old_known: bool = True
    """False when the old manager wasn't known: None then means unknown, not "none" (R23)."""
    new_known: bool = True
    """The same, for the new manager."""

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Change":
        kind, name, old, new = data["kind"], data["name"], data["old"], data["new"]
        old_known, new_known = data["old_known"], data["new_known"]
        if kind not in CHANGE_KINDS or not isinstance(name, str):
            raise ValueError(f"a change of kind {kind!r} for {name!r}")
        if any(value is not None and not isinstance(value, str) for value in (old, new)):
            raise ValueError(f"the change for {name} has a manager that isn't a name")
        if not isinstance(old_known, bool) or not isinstance(new_known, bool):
            raise ValueError(f"the change for {name} has no known flags")
        return cls(kind, name, old, new, old_known, new_known)


@dataclass(frozen=True)
class Entry:
    """One change in the outbox: `seq` is never reused, and `at` is its rebuild's time."""

    seq: int
    at: float
    change: Change

    def to_json(self) -> dict[str, Any]:
        return {"seq": self.seq, "at": self.at, "change": asdict(self.change)}


@dataclass(frozen=True)
class Outbox:
    """The changes no consumer has acked yet, oldest first (GRO-71, OB4).

    `next` is the seq the next change takes, and `acked` the last seq acked."""

    entries: tuple[Entry, ...] = ()
    next: int = 1
    acked: int = 0

    @property
    def lost(self) -> int:
        """How many changes past `acked` were dropped at the limit, unread."""
        first = self.entries[0].seq if self.entries else self.next
        return first - self.acked - 1

    def to_json(self) -> dict[str, Any]:
        entries = [entry.to_json() for entry in self.entries]
        return {"next": self.next, "acked": self.acked, "entries": entries}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Outbox":
        following, acked, listed = data["next"], data["acked"], data["entries"]
        if not (_is_int(following) and _is_int(acked) and 0 <= acked < following):
            raise ValueError(f"the outbox header is out of range: {following!r}, {acked!r}")
        if not isinstance(listed, list):
            raise ValueError("the outbox entries aren't a list")
        entries, last = [], acked
        for item in listed:
            seq, at = item["seq"], item["at"]
            # Entries are one run, ending at next - 1: only the oldest drop (OB7).
            if not _is_int(seq) or not last < seq < following or (entries and seq != last + 1):
                raise ValueError(f"outbox seq {seq!r} is out of order")
            if not _is_finite(at):
                raise ValueError(f"outbox seq {seq} has a time that isn't a finite number")
            entries.append(Entry(seq, float(at), Change.from_json(item["change"])))
            last = seq
        if entries and last != following - 1:
            raise ValueError(f"the outbox ends at seq {last}, not {following - 1}")
        return cls(tuple(entries), following, acked)

    def appended(self, changes: list[Change], at: float) -> "Outbox":
        """With `changes` added at seqs from `next`, keeping at most OUTBOX_LIMIT entries."""
        if not changes:
            return self
        added = tuple(Entry(self.next + i, at, change) for i, change in enumerate(changes))
        kept = (self.entries + added)[-OUTBOX_LIMIT:]
        return Outbox(kept, self.next + len(changes), self.acked)


class Index:
    def __init__(
        self,
        slices: Mapping[str, Slice],
        errors: Mapping[str, tuple[str, ...]],
        holds: Mapping[str, Hold],
    ) -> None:
        self._slices = dict(slices)
        self._errors = dict(errors)
        self._holds = dict(holds)

    def names(self) -> frozenset[str]:
        """Every routable name: declared in a cluster, stale or not."""
        return frozenset(self._slices)

    def slice(self, name: str) -> Slice | None:
        return self._slices.get(name)

    def manager(self, name: str) -> str | None:
        found = self._slices.get(name)
        return None if found is None else found.manager

    def run(self, name: str) -> str | None:
        found = self._slices.get(name)
        return None if found is None else found.run

    def holds(self) -> tuple[Hold, ...]:
        return tuple(self._holds[name] for name in sorted(self._holds))

    def hold(self, name: str) -> Hold | None:
        return self._holds.get(name)

    def errors(self) -> dict[str, tuple[str, ...]]:
        """Validation failures, by cluster home."""
        return dict(self._errors)


@dataclass(frozen=True)
class Baseline:
    """What `baseline.json` holds: what a rebuild diffs against, and its outbox."""

    holds: dict[str, Hold]
    published: "Published | None"
    """None before any rebuild published names: the snapshots stand in (B16)."""
    outbox: Outbox
    read_at: float | None = None
    """When the helper answer the last commit was built from was read."""


@dataclass(frozen=True)
class Refresh:
    index: Index
    rebuilt: bool
    changes: tuple[Change, ...]


Reader = Callable[[], list[clusters.ClusterRecord]]


def refresh(
    paths: Paths,
    read: Reader = clusters.read,
    now: float | None = None,
    lock_wait: float = LOCK_WAIT_SECONDS,
) -> Refresh:
    """The index as the clusters stand now, after one revision check (KTD1).

    Raises clusters.HelperUnavailable when the helper can't answer, and
    IndexUnavailable when the index's own state can't be used: the caller says
    so plainly and never infers "no manager" (R23)."""
    now = time.time() if now is None else now
    read_at = time.time()
    records = _distinct(read())
    key = _key(records)
    files = _Files(paths)
    cached = files.cached(key)
    if cached is not None:
        return Refresh(cached, False, ())
    if not records and not files.has_state():
        return Refresh(Index({}, {}, {}), False, ())  # no clusters: write nothing (KTD13)
    with files.locked(lock_wait) as held:
        # Another process may have rebuilt while we waited, from this answer or a later one.
        cached = files.cached(key, newer_than=read_at)
        if cached is not None:
            return Refresh(cached, False, ())
        # Without the lock, build in memory only: the holder writes, and reports the changes.
        return _rebuild(files, records, key, now, read_at, write=held)


def pending(paths: Paths) -> Outbox:
    """The changes rebuilds made that no consumer has acked, read without the lock.

    Delivery is at least once: a consumer that dies before it acks reads the same
    entries again, so it keys what it does on `(seq, at)`: a seq can come back after a
    lost or restored baseline. Raises IndexUnavailable."""
    return _Files(paths).baseline().outbox


def ack(paths: Paths, through: int, at: float, lock_wait: float = LOCK_WAIT_SECONDS) -> bool:
    """Drop the outbox's entries up to and including seq `through`, whose `at` was read as `at`.

    Acking at or below what is already acked does nothing and returns True. It
    returns False, changing nothing, when the rebuild lock isn't taken within
    `lock_wait`. Raises StaleAck when the outbox no longer holds the entry the
    consumer read at `through` (the baseline was lost or replaced since, or the
    limit dropped it): the consumer reads `pending` again. Raises ValueError for
    a seq that isn't a whole number, and IndexUnavailable when the index's state
    can't be used."""
    files = _Files(paths)
    if not _acks(files.baseline().outbox, through, at):
        return True
    with files.locked(lock_wait) as held:
        if not held:
            return False
        state = files.baseline()  # a rebuild may have run since the first read
        if not _acks(state.outbox, through, at):
            return True
        entries = tuple(entry for entry in state.outbox.entries if entry.seq > through)
        outbox = Outbox(entries, state.outbox.next, through)
        try:
            files.commit(replace(state, outbox=outbox))
            files.drop_legacy()
        except OSError as error:
            raise IndexUnavailable(f"the index can't be written: {error}") from None
    return True


def _acks(outbox: Outbox, through: int, at: float) -> bool:
    """Whether acking `through` changes `outbox`.

    The entry at `through` must be the one the consumer read: a seq is never
    reused within one outbox, but a lost or older baseline gives seqs out again,
    each with its own refresh's `at` (GRO-86, D5)."""
    if not _is_int(through):
        raise ValueError(f"seq {through!r} isn't a whole number")
    if through <= outbox.acked:
        return False
    if not any(entry.seq == through and entry.at == at for entry in outbox.entries):
        raise StaleAck(
            f"the outbox no longer holds seq {through} as read at {at!r}; read pending again"
        )
    return True


def _distinct(records: list[clusters.ClusterRecord]) -> list[clusters.ClusterRecord]:
    """One record per cluster: a home registered under two paths counts once."""
    seen: set[str] = set()
    kept = []
    for record in records:
        home = os.path.realpath(record.home)
        if home not in seen:
            seen.add(home)
            kept.append(record)
    return kept


def _key(records: list[clusters.ClusterRecord]) -> list[list[Any]]:
    """What decides a rebuild: each cluster's home, status, reason and revisions."""
    return sorted(
        [
            os.path.realpath(record.home),
            record.status,
            record.reason,
            record.revision,
            record.stored_revision,
            None if record.instance is None else record.instance.suffix,
        ]
        for record in records
    )


def _problem(record: clusters.ClusterRecord) -> str | None:
    if record.status == "unreadable":
        return record.reason or "cluster.toml can't be read"
    if record.stored_revision != record.revision:
        return HAND_EDITED
    if record.declaration is not None and _holds_non_finite(record.declaration):
        # Written to a snapshot it would fail every write (OB9): fail this cluster alone.
        return "cluster.toml declares a number that isn't finite (nan or inf)"
    return None


def _holds_non_finite(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, Mapping):
        return any(_holds_non_finite(item) for item in value.values())
    if isinstance(value, list | tuple):
        return any(_holds_non_finite(item) for item in value)
    return False


def _rebuild(
    files: "_Files",
    records: list[clusters.ClusterRecord],
    key,
    now: float,
    read_at: float,
    write: bool,
) -> Refresh:
    snapshots = files.snapshots()
    state = files.baseline()
    if state.read_at is not None and read_at < state.read_at <= time.time():
        # Built from an answer older than the committed one, whose cache may be lost:
        # never write it over the baseline (OB2's cache deletion made this reachable).
        # A stamp in the future means the clock was set back, so it orders nothing.
        write = False
    held_before = state.holds
    published_before = state.published
    holds = dict(held_before)
    present = [
        (os.path.realpath(record.home), record) for record in records if record.status != "missing"
    ]
    failing: dict[str, list[str]] = {}
    current: dict[str, Declared] = {}
    for home, record in present:
        suffix = None if record.instance is None else record.instance.suffix
        if record.status == "ok":
            current[home] = Declared(home, suffix, record.declaration or {})
        problem = _problem(record)
        if problem is not None:
            failing[home] = [problem]
    graph = _build(present, current, snapshots, failing)
    # A failing cluster with a snapshot places the clusters below it by its last good
    # pointers. One without places them by what it declares now, or (unreadable) not at all.
    unplaced = sorted(home for home in failing if home not in snapshots)

    slices: dict[str, Slice] = {}
    kept: dict[str, dict[str, Any]] = {}
    for home, record in present:
        if home in failing:
            reason = "; ".join(failing[home])
            if home in snapshots:
                kept[home] = snapshots[home]
                for data in snapshots[home]["slices"]:
                    slices[data["name"]] = _stale(Slice.from_json(data), reason)
            elif home in current:
                for found in unknown(current[home], reason):
                    slices[found.name] = found
            continue
        stale = _failing_above(home, graph.parent, failing)
        made = [graph.slices[name] for name in graph.names.get(home, [])]
        if stale is None and unplaced and any(found.orphan for found in made):
            what = (
                "can't be read" if all(h not in current for h in unplaced) else "fails validation"
            )
            stale = f"a cluster that {what} may point at this one: " + ", ".join(unplaced)
        for found in made:
            slices[found.name] = found if stale is None else _stale(found, stale)
        if stale is not None:
            # A view through a failing cluster is not a good one: keep the last, if any.
            if home in snapshots:
                kept[home] = snapshots[home]
            continue
        kept[home] = {
            "format": FORMAT,
            "home": home,
            "revision": record.revision,
            "suffix": current[home].suffix,
            "declaration": current[home].declaration,
            "slices": [found.to_json() for found in made],
        }

    # Snapshots stand in only where no published names were written yet.
    before = _published_from(snapshots) if published_before is None else published_before
    # A validation failure never makes a name gone: a name published from a cluster
    # that fails now, and that nothing read now names, keeps what was published of it.
    for name, entry in before.items():
        home = entry["agent"]["home"]
        if name not in slices and home in failing:
            slices[name] = _unknown(name, entry["agent"], "; ".join(failing[home]))
    published = _publish(slices, before, held_before)
    changes = _changes(before, published, holds, now)
    errors = {home: tuple(reasons) for home, reasons in failing.items()}
    if not write:
        return Refresh(Index(slices, errors, holds), True, ())
    outbox = state.outbox.appended(changes, now)
    baseline = Baseline(holds, published, outbox, read_at)
    files.write(kept, snapshots, baseline, state, key, read_at, slices, errors)
    return Refresh(Index(slices, errors, holds), True, tuple(changes))


def _build(present, current, snapshots, failing: dict[str, list[str]]):
    """The graph, with each failing cluster that has a snapshot read from it.

    A graph error can make a cluster fail that passed on its own (a sealed
    `reports_at` typo), so a cluster the graph puts an error on falls back to
    its snapshot, until no new one does. Fallbacks only grow, so this settles,
    and a cluster that falls back fails with the reasons that made it fall
    back, even where another cluster's declaration caused them. `failing`
    gains those reasons and the errors of the settled graph."""

    def graph_for(used: set[str]):
        inputs = []
        opaque = set()  # failing, unreadable and never good: nothing is known of them
        for home, _record in present:
            if home in used:
                snapshot = snapshots[home]
                inputs.append(Declared(home, snapshot["suffix"], snapshot["declaration"]))
            elif home in current:
                inputs.append(current[home])
            else:
                opaque.add(home)
        return build(inputs, opaque=opaque)

    base = set(failing)  # failing on their own record
    used = {home for home in base if home in snapshots}
    while True:
        graph = graph_for(used)
        more = {home for home in graph.errors if home in snapshots} - used
        for home in more:
            listed = failing.setdefault(home, [])
            listed.extend(reason for reason in graph.errors[home] if reason not in listed)
        if not more:
            break
        used |= more
    for home, reasons in graph.errors.items():
        listed = failing.setdefault(home, [])
        listed.extend(reason for reason in reasons if reason not in listed)
    return graph


def _stale(found: Slice, reason: str) -> Slice:
    """`found`, marked stale: with no manager, its manager is then not known,
    which is not "none" (R23)."""
    return replace(found, stale=reason, known=found.known and found.manager is not None)


def _unknown(name: str, agent: Mapping[str, Any], reason: str) -> Slice:
    """A name that was published, kept with nothing known of the org but its own fields."""
    return Slice(
        name=name,
        declared_name=agent["declared_name"],
        home=agent["home"],
        role=agent["role"],
        run=agent["run"],
        mission=agent["mission"],
        manager=None,
        known=False,
        orphan=False,
        stale=reason,
    )


def _failing_above(home: str, parent: Mapping[str, str], failing: Mapping[str, list[str]]):
    seen = {home}
    above = parent.get(home)
    while above is not None and above not in seen:
        if above in failing:
            return f"a cluster above this one fails validation: {'; '.join(failing[above])}"
        seen.add(above)
        above = parent.get(above)
    return None


Published = dict[str, dict[str, Any]]
"""Each routable name, mapped to its last-known manager and its own fields:
{"manager": ..., "known": ..., "agent": {"home": ..., "declared_name": ..., ...}}."""

AGENT_FIELDS = ("home", "declared_name", "role", "run", "mission")


def _agent(found: Mapping[str, Any]) -> dict[str, Any]:
    return {field: found[field] for field in AGENT_FIELDS}


def _published_from(snapshots) -> Published:
    return {
        data["name"]: {"manager": data["manager"], "known": data["known"], "agent": _agent(data)}
        for snapshot in snapshots.values()
        for data in snapshot["slices"]
    }


def _publish(slices: Mapping[str, Slice], before: Published, held: Mapping[str, Hold]) -> Published:
    """What this rebuild publishes, and so the baseline changes are taken from.

    A name already published moves only to a current slice's known manager: a
    stale or unknown slice keeps the last one, and its change is reported once
    the slice is current. A name new to the list takes its slice's manager, or,
    when that isn't known, the one its hold kept."""
    published = {}
    for name, found in slices.items():
        if name in before:
            if found.known and found.stale is None:
                manager, known = found.manager, True
            else:
                manager, known = before[name]["manager"], before[name]["known"]
        elif found.known:
            manager, known = found.manager, True
        elif name in held and held[name].manager is not None:
            manager, known = held[name].manager, True
        else:
            manager, known = None, False
        published[name] = {"manager": manager, "known": known, "agent": _agent(vars(found))}
    return published


def _changes(before: Published, published: Published, holds: dict[str, Hold], now: float):
    """Holds made and dropped in `holds`, and what changed from `before` to `published`.

    Every name the last rebuild published and this one doesn't is held, known
    or not (KTD7)."""
    changes = []
    for name in sorted(set(before) - set(published)):
        if name not in holds:
            manager = before[name]["manager"] if before[name]["known"] else None
            holds[name] = Hold(name, now, manager)
            changes.append(Change("held", name, old=manager, old_known=before[name]["known"]))
    for name in list(holds):
        if name in published:
            del holds[name]
    for name in sorted(published):
        new = published[name]
        if name not in before:
            changes.append(Change("added", name, new=new["manager"], new_known=new["known"]))
        elif (new["manager"], new["known"]) != (before[name]["manager"], before[name]["known"]):
            old = before[name]
            changes.append(
                Change(
                    "manager",
                    name,
                    old=old["manager"],
                    new=new["manager"],
                    old_known=old["known"],
                    new_known=new["known"],
                )
            )
    return changes


class _Files:
    """The index's files: a cache that can be wiped, and the state that can't."""

    def __init__(self, paths: Paths) -> None:
        self.cache = paths.cache / "index.json"
        self.state = paths.state / "index"
        self.snapshot_dir = self.state / "last-good"
        self.baseline_file = self.state / "baseline.json"
        # Written before GRO-71, and read only while no baseline.json exists (OB8).
        self.holds_file = self.state / "holds.json"
        self.published_file = self.state / "published.json"
        self.lock_file = self.state / "lock"

    def has_state(self) -> bool:
        try:
            return any(
                path.exists()
                for path in (
                    self.baseline_file,
                    self.holds_file,
                    self.published_file,
                    self.snapshot_dir,
                )
            )
        except OSError as error:
            raise IndexUnavailable(f"{self.state} can't be read: {error}") from None

    @contextmanager
    def locked(self, wait: float) -> Iterator[bool]:
        """Hold the rebuild lock, waiting at most `wait` seconds; yields whether it is held."""
        _make_dirs(self.state)
        try:
            descriptor = os.open(self.lock_file, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise IndexUnavailable(f"{self.lock_file} can't be opened: {error}") from None
        try:
            yield _take(descriptor, time.monotonic() + wait)
        finally:
            os.close(descriptor)

    def cached(self, key, newer_than: float | None = None) -> Index | None:
        """The cached index, when it was built from this answer of the helper's,
        or (with `newer_than`) from one read later than that time.

        A stamp in the future means the clock was set back, so it orders nothing,
        as in `_rebuild`'s commit guard (GRO-86). A symlinked cache file is a miss,
        and a symlinked cache folder is refused."""
        _check_canonical(self.cache.parent)
        data = _load(self.cache)
        if not isinstance(data, dict) or data.get("format") != FORMAT:
            return None
        later = newer_than is not None and _is_number(data.get("read_at"))
        if data.get("key") != key and not (later and newer_than < data["read_at"] <= time.time()):
            return None
        try:
            slices = {name: Slice.from_json(item) for name, item in data["slices"].items()}
            errors = {home: tuple(reasons) for home, reasons in data["errors"].items()}
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        # Damaged, the baseline is reported, as on a rebuild.
        return Index(slices, errors, self.baseline().holds)

    def snapshots(self) -> dict[str, dict[str, Any]]:
        """The last-good snapshots. A symlinked one is skipped, and the rebuild
        writes or removes it in place of the link (GRO-90)."""
        _check_canonical(self.snapshot_dir)
        found = {}
        # glob reads an unreadable folder as empty, which would drop every fallback.
        try:
            exists = self.snapshot_dir.is_dir()
            if exists and not os.access(self.snapshot_dir, os.R_OK | os.X_OK):
                raise PermissionError("the folder can't be read")
            paths = sorted(self.snapshot_dir.glob("*.json")) if exists else []
        except OSError as error:
            raise IndexUnavailable(f"{self.snapshot_dir} can't be read: {error}") from None
        for path in paths:
            try:
                text = _read(path).decode()
            except FileNotFoundError:
                continue  # gone since the glob: nothing to keep
            except UnicodeDecodeError:
                continue  # damaged: rebuilt from the clusters
            except OSError as error:  # unread, it would be deleted as unwanted
                if error.errno == errno.ELOOP:
                    continue  # a symlink, dangling or not: never followed
                raise IndexUnavailable(f"{path} can't be read: {error}") from None
            try:
                data = json.loads(text)
            except ValueError:
                continue  # damaged: rebuilt from the clusters
            if _is_snapshot(data):
                found[data["home"]] = data
        return found

    def baseline(self) -> Baseline:
        """The holds, the published names and the outbox. A damaged file is
        reported, never read as empty: that would drop holds, let names leave
        without one, or lose changes no consumer has read."""
        _check_canonical(self.state)
        text = self._bytes(self.baseline_file)
        if text is None:
            legacy = Baseline(self._legacy_holds(), self._legacy_published(), Outbox())
            # A writer that migrates commits baseline.json before it deletes the legacy
            # files, so a legacy file missed here means the baseline is there now.
            text = self._bytes(self.baseline_file)
            if text is None:
                return legacy
        try:
            data = json.loads(text)
            if data["format"] != BASELINE_FORMAT:
                raise ValueError(f"format {data['format']!r}")
            read_at = data.get("read_at")  # None in a baseline written before it was kept
            if read_at is not None and not _is_finite(read_at):
                raise ValueError(f"read_at {read_at!r}")
            return Baseline(
                _holds_from(data["holds"]),
                _names_from(data["names"]),
                Outbox.from_json(data["outbox"]),
                read_at,
            )
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise IndexUnavailable(
                f"{self.baseline_file} is damaged ({error!r}); mycelium won't guess who is"
                " on hold, who left or what changed"
            ) from None

    def commit(self, baseline: Baseline) -> None:
        """Replace baseline.json whole: its holds, names and outbox commit together (OB1)."""
        holds = baseline.holds
        data = {
            "format": BASELINE_FORMAT,
            "holds": [holds[name].to_json() for name in sorted(holds)],
            "names": baseline.published or {},
            "outbox": baseline.outbox.to_json(),
            "read_at": baseline.read_at,
        }
        _write(self.baseline_file, data, durable=True)

    def drop_legacy(self) -> None:
        """Delete the pre-GRO-71 files once baseline.json is committed (OB8)."""
        for path in (self.holds_file, self.published_file):
            with suppress(FileNotFoundError):
                path.unlink()

    def _bytes(self, path: Path) -> bytes | None:
        try:
            return _read(path)  # json decodes it, or calls it damaged
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise IndexUnavailable(
                    f"{path} is a symlink; mycelium does not follow one"
                ) from None
            raise IndexUnavailable(f"{path} can't be read: {error}") from None

    def _legacy_holds(self) -> dict[str, Hold]:
        text = self._bytes(self.holds_file)
        if text is None:
            return {}
        try:
            data = json.loads(text)
            if data["format"] != FORMAT:
                raise ValueError(f"format {data['format']!r}")
            return _holds_from(data["holds"])
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise IndexUnavailable(
                f"{self.holds_file} is damaged ({error!r}); mycelium won't guess who is on hold"
            ) from None

    def _legacy_published(self) -> Published | None:
        text = self._bytes(self.published_file)
        if text is None:
            return None
        try:
            data = json.loads(text)
            if data["format"] != FORMAT:
                raise ValueError(f"format {data['format']!r}")
            return _names_from(data["names"])
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise IndexUnavailable(
                f"{self.published_file} is damaged ({error!r}); mycelium won't guess who left"
            ) from None

    def write(self, kept, before, baseline: Baseline, read: Baseline, key, read_at, slices, errors):
        """Write what changed: `before` and `read` are the snapshots and the
        baseline the rebuild read.

        Every folder is made and checked writable first, so a folder that can't
        be written stops the rebuild before it changes anything. Then, in order
        (OB2): the cache is deleted, so it never outlives the baseline it was
        built from; the baseline is committed, holds, names and new outbox
        entries in one replace; snapshots are written and the unwanted ones
        removed, only once the commit holds their names; the cache is written;
        and the legacy files go. A crash before the commit changes nothing, and
        one after it leaves the changes in the outbox. The cache's deletion and
        the commit are fsynced, so this order holds past an OS crash too (D2)."""
        for folder in (self.state, self.snapshot_dir, self.cache.parent):
            _make_dirs(folder)
            if not os.access(folder, os.W_OK | os.X_OK):
                raise IndexUnavailable(f"{folder} can't be written")
        try:
            with suppress(FileNotFoundError):
                self.cache.unlink()
            if baseline != read or not self.baseline_file.exists():
                _sync_folder(self.cache.parent)  # the deletion holds before the commit does
                self.commit(baseline)
            wanted = {_snapshot_name(home) for home in kept}
            for home, data in kept.items():
                if before.get(home) != data:
                    _write(self.snapshot_dir / _snapshot_name(home), data)
            for path in self.snapshot_dir.glob("*.json"):
                if path.name not in wanted:
                    path.unlink()
            _write(
                self.cache,
                {
                    "format": FORMAT,
                    "read_at": read_at,
                    "key": key,
                    "slices": {name: found.to_json() for name, found in slices.items()},
                    "errors": {home: list(reasons) for home, reasons in errors.items()},
                },
            )
            self.drop_legacy()
        except OSError as error:
            raise IndexUnavailable(f"the index can't be written: {error}") from None


def _holds_from(listed: Any) -> dict[str, Hold]:
    if not isinstance(listed, list):
        raise ValueError("the holds aren't a list")
    return {item["name"]: Hold.from_json(item) for item in listed}


def _names_from(names: Mapping[str, Any]) -> Published:
    for name, entry in names.items():
        manager, known = entry["manager"], entry["known"]
        if not isinstance(known, bool):
            raise ValueError(f"the entry for {name!r} has no known flag")
        if manager is not None and not isinstance(manager, str):
            raise ValueError(f"{name} has a manager that isn't a name")
        agent = entry["agent"]
        if not all(isinstance(agent[field], str) for field in AGENT_FIELDS if field != "role"):
            raise ValueError(f"the entry for {name!r} has fields that aren't text")
        if agent["role"] is not None and not isinstance(agent["role"], str):
            raise ValueError(f"the entry for {name!r} has a role that isn't text")
    return {
        name: {"manager": e["manager"], "known": e["known"], "agent": _agent(e["agent"])}
        for name, e in names.items()
    }


def _take(descriptor: int, deadline: float) -> bool:
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite(value: Any) -> bool:
    """A number mycelium can write: not a bool, NaN or an infinity (N3, OB9)."""
    try:
        return _is_number(value) and math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _is_snapshot(data: Any) -> bool:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        return False
    if not isinstance(data.get("home"), str) or not isinstance(data.get("declaration"), dict):
        return False
    if data.get("suffix") is not None and not isinstance(data["suffix"], str):
        return False
    try:
        for item in data["slices"]:
            Slice.from_json(item)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return True


def _snapshot_name(home: str) -> str:
    return hashlib.sha256(home.encode()).hexdigest()[:32] + ".json"


def _load(path: Path) -> Any:
    """`path` as JSON, or None when it is missing, damaged or a symlink."""
    try:
        return json.loads(_read(path))
    except (OSError, ValueError):
        return None


def _read(path: Path) -> bytes:
    """`path`'s bytes, never through a symlink: a link raises OSError (ELOOP)."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read()


def _write(path: Path, data: Any, durable: bool = False) -> None:
    """Replace `path` whole: a reader sees the old file or the new one, never part.

    A non-finite number fails before the replace, so mycelium never writes one
    (OB9), and the failure is reported as IndexUnavailable. `durable` fsyncs the
    new file before the replace and its folder after (GRO-86, D2): a folder
    fsync that fails is reported too, though the new file is already in place."""
    _make_dirs(path.parent)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(data, handle, sort_keys=True, allow_nan=False)
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException as error:
        with suppress(OSError):
            os.unlink(temporary)
        if isinstance(error, ValueError):
            raise IndexUnavailable(f"{path} can't be written: {error}") from None
        raise
    if durable:
        try:
            _sync_folder(path.parent)
        except OSError as error:
            raise IndexUnavailable(
                f"{path} was replaced, but its folder can't be synced: {error}"
            ) from None


def _sync_folder(folder: Path) -> None:
    """fsync a folder, so the names it holds survive an OS crash."""
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _make_dirs(folder: Path) -> None:
    """Create `folder` and its missing parents, owner-only.

    Like the store, the index never follows a symlink below the XDG folder:
    one anywhere in the path, dangling or not, is refused before anything is
    created through it."""
    existing = _check_canonical(folder)
    missing = []
    while folder != existing:
        missing.append(folder)
        folder = folder.parent
    for new in reversed(missing):
        try:
            new.mkdir(mode=0o700)
        except FileExistsError:
            continue  # another process made it a moment ago
        except OSError as error:
            raise IndexUnavailable(f"{new} can't be made: {error}") from None
        try:
            new.chmod(0o700)
        except OSError as error:
            raise IndexUnavailable(f"{new} can't be made owner-only: {error}") from None


def _check_canonical(folder: Path) -> Path:
    """Refuse `folder` when a symlink lies anywhere in its path, dangling or not;
    return the deepest part of it that exists. Reads check this as writes do."""
    existing = folder
    while not os.path.lexists(existing):
        existing = existing.parent
    try:
        canonical = existing.resolve() == existing and existing.is_dir()
    except (OSError, RuntimeError):  # Python 3.11 raises RuntimeError on a symlink loop
        canonical = False
    if not canonical:
        raise IndexUnavailable(
            f"{folder} is not canonical (a symlink?); mycelium does not follow one"
        )
    return existing
