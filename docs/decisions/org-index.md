---
type: decision
title: "The org index: one helper boundary, graph checks in mycelium"
description: How mycelium reads clusters before the helper ships, where the graph is resolved and validated, and what a failing or vanished cluster leaves in state.
decided: 2026-11-01
ticket: GRO-48
---

# The org index

**mycelium reads clusters only through `mycelium.clusters`, the one module
that runs `kodhama-cluster read --json`.** It follows hub plan U14 and KTD1,
KTD7 and KTD18 (`areas/agent-comms/plans/2026-10-27-feat-mycelium-plan.md`,
revision `b22d0b38`), and the cluster spec (`areas/hq-resume/spec-clusters.md`
at `d2e622f`). mycelium never parses TOML (KTD1, spec §2.4).

**2026-11-01 decision: a stub shape until the helper ships.** The helper
isn't released. The spec says only that `read --json` returns every
registered cluster and its revision. The shape mycelium reads was posted on
GRO-48 and passed to the helper's owner. Each record carries:

- `home` and `status` (`ok`, `missing` or `unreadable`), plus a `reason`;
- `revision`, computed now, and `stored_revision`, the one in the file;
- `instance`, the checkout's id and suffix (§3);
- `declaration`, the `cluster.toml` as data.

When the real helper ships, `clusters.py` is the only module that changes.
Until then the tests run a fake helper, `tests/fake_cluster_helper.py`. Its
fixtures under `tests/fixtures/clusters/` stand in for the helper's shared
set, which doesn't exist yet.

**2026-11-01 decision: mycelium resolves and validates the graph itself**, in
`mycelium.topology`: effective names (§3), `reports_at` and `exclude` (§2.2),
links (§2.1, KTD15) and the §5.1 checks. The spec doesn't say the helper does
this, so mycelium does it from the declarations. If the helper later returns
resolved pointers or validation results, `topology.py` is what that replaces.

- Turned down: waiting for the helper to resolve the graph. U4, U5 and U6
  need the index first.

**2026-11-01 decision: what a cluster's state leaves behind.**

- **A cluster that fails validation keeps its last good entry, marked stale**
  (KTD18). Failing means unreadable TOML, an unknown schema, a hand edit
  (`stored_revision` ≠ `revision`) or any §5.1 error. Its names stay routable.
- **A failing cluster with no last good entry yet** keeps its names routable.
  Their slice says nothing else is known (`known = false`, manager unknown),
  which is not "no manager" (R23). When the cluster's file still parses (a
  hand edit, a graph error), its names and pointers still place the clusters
  around it, which are marked stale through it. When it can't be read at
  all, a pointer to it stays valid. A link to a name no readable cluster
  declares becomes a warning, since it can't be checked. Every orphan's slice
  is marked stale, since the unreadable cluster may be its manager.
- **A registered home that is gone, or holds no `cluster.toml`, is
  `missing`.** Its names leave the clusters and get a hold record. That
  record keeps the last-known manager, taken from the graph before the
  removal (KTD7).
- **A slice is stale when any cluster on its path to the root fails** (R21).
- **A last-good snapshot is kept for every cluster that validates**, not only
  for failing ones. A cluster can fall back only to a snapshot taken while it
  was good. The snapshots also give each hold its last-known manager after a
  cache wipe.

**Where the files live** (R28): the index in `cache/index.json`; snapshots in
`state/index/last-good/`, holds in `state/index/holds.json`, and the rebuild
lock in `state/index/lock`. A rebuild runs under an exclusive `flock`, and
every file is replaced whole. Hold records are written before any snapshot
is removed, so a process killed mid-write can't lose a hold.

- A caller that can't take the lock within a second builds the index in
  memory and writes nothing, so a hook stays inside its timeout.
- The cache records when its helper answer was read. A caller holding an
  older answer uses a newer cache rather than overwrite it.
- Like the store, the index refuses a symlink below the XDG folder.
- A damaged cache or snapshot is rebuilt from the clusters. Damaged hold
  records are reported, never read as "no holds". A rebuild with no clusters and no earlier state
writes nothing (KTD13).

**A known limit:** the index rebuilds when a cluster's registration, status,
reason or revision changes. A move or a new checkout changes one of them. A
symlink retargeted with no other change isn't seen until one does.

**Left to later units:** ending a hold, forwarding its mail and raising
alerts belong to U5 and `sweep`. Org events come from the audit log (KTD2,
U6). A rebuild only returns its changes: names added, names held, managers
changed.

**2026-11-01 entry: the lead's review of `da79b49` (GRO-48 comment
`42b48dd8`).** Four rules change. The entries above stand as the record of
what came first.

- **A graph error above keeps the clusters below where they were.** A
  cluster can fail on a graph check alone, for example a sealed `reports_at`
  typo. A cluster the graph puts an error on falls back to its snapshot's
  pointers, until no new one does. Fallbacks only grow, so this settles. A
  cluster that falls back fails, with the reasons that made it fall back, so
  a clash between two clusters is reported on each side that falls back for
  it. The clusters below a failing one keep their last good place and are
  marked stale through it. No snapshot is written from a stale view, and an
  existing one is kept. When a failing cluster has no snapshot, every orphan is marked
  stale, because the failing cluster may be its manager. Before, only an
  unreadable cluster did this. `topology.build(declarations)` is still the
  module's one entry.
- **Names the last rebuild published are kept in state**, in
  `state/index/published.json`, each with its last-known manager or a flag
  that none is known. Changes are the difference between that list and the
  new one. A name that leaves gets a hold whether its manager was known or
  not. A name new to the list takes its slice's manager, or the one its hold
  kept. A name already on it moves only to a current slice's known manager,
  so a change seen while stale is reported once the slice is current. A
  cache wipe reports nothing, and a name a hold has ended for isn't held
  again from an old snapshot. A change says when a manager isn't known
  (`old_known`, `new_known`), so `None` never reads as "no manager" (R23).
  Like hold records, a damaged file is reported, not read as empty.
- **A state or cache folder that can't be read, made or written stops the
  rebuild before it writes anything**, with `IndexUnavailable`, and so does a
  snapshot file that can't be read. A damaged one is still rebuilt, and one
  gone by the time it is read is skipped. A write that fails partway also
  raises `IndexUnavailable`. Holds, then published names, are still written
  first.
- **A NUL in an agent's `cwd`, `reports_at` or `exclude` fails that
  cluster.** The agent stays routable, and the rest of the graph is built.

Known limit, as the lead ruled on the third floor review: a cluster can fail
for an error another cluster's declaration put on it, such as the target of
a pointer conflict, and stays failing, its reports stale, until that
declaration is fixed. Clearing such a cluster on a recheck of its own
declaration was tried and turned down: each of three reviews found it hid or
misplaced errors, the worst a clash reported on neither side. It can come
back as its own story.

Turned down, as the review asked: holding every name on an empty helper
answer while state exists is the designed KTD7 outcome. A decision may use a
cache read slightly later than its own answer, and the next refresh corrects
it.

**2026-11-07 decision: a failing cluster keeps every name it had, as the
lead's second review asked.**

- **Each published name also keeps its own fields**: home, declared name,
  role, run and mission. A cluster that fails keeps every name the last
  rebuild published from it, even one that no snapshot of it holds: a
  cluster seen only through a failing parent never got a snapshot, and a
  name added while a cluster was stale isn't in its older one. Such a name's
  slice comes from those fields, marked stale with the reason and its
  manager unknown, so a validation failure still never makes a name gone. A
  name already placed by what is read now keeps that place.
- **A stale slice that names no manager says its manager is unknown**
  (`known = false`): stale, it may simply not know it (R23).
- **The published names are checked on a cache hit too**, as hold records
  are, so a damaged file is reported whether or not the index is rebuilt.

**2026-11-23 ruling: a missing published list (B16; U4c U4, GRO-81).**
Hub plan `areas/agent-comms/plans/2026-11-15-u4c-name-records.md` at
`980a81c` rules matrix row B16, which the scenario matrix left undefined.

- **When `published.json` is missing while last-good snapshots exist, the
  snapshots stand in for it**, so a name in an unchanged snapshot is not
  reported as added. This is the code's own rule, now the contract:
  "Snapshots stand in only where no published names were written yet"
  (`_rebuild` in `src/mycelium/index.py`), and the reader returns `None`
  before any list was written.
- **A missing file is not a damaged one**, so the 2026-11-01 rule that "a
  damaged file is reported, not read as empty" doesn't apply to it.
- Pinned by
  `test_a_missing_published_list_with_snapshots_reports_no_snapshot_name_as_added`
  (`tests/test_index.py`).

**2026-12-02 entry: a durable outbox for rebuild changes (GRO-71).** Hub
plan `areas/agent-comms/plans/2026-11-25-gro-71-index-outbox.md` at
`b087821`, accepted by kodhama-pm on 2026-11-25 (GRO-71 comment
`f3d2ce4c`). That acceptance also closed B13 only with a pin and sent two
residuals into the build (a non-finite declaration, and OB2's missing cache),
which the 2026-12-02 assignment (comment `25f64cc2`) carried. A rebuild replaced its
baseline before it returned its changes, so a failed write after that, a
caller that died, or one that ignored the result lost them for good. Two
earlier lines are superseded, and stay above as written: "A rebuild only
returns its changes" (the 2026-11-01 decision on what a cluster's state
leaves behind), and "Holds, then published names, are still written first"
(the 2026-11-01 entry on the lead's review).

- **One file, one commit (OB1).** `state/index/baseline.json` replaces
  `holds.json` and `published.json`: `{"format": 2, "holds", "names",
  "outbox", "read_at"}`, replaced whole. Holds, published names and new outbox entries
  commit together or not at all. This also closes B14 (a name held, then a
  failed published write: the retry no longer reports it held) and B15 (a
  hold's manager lost the same way).
- **The order around the commit (OB2, OB3).** Before it, the cache is
  deleted, so a cache never outlives the baseline it was built from. A cache
  already gone is fine, and one that can't be deleted stops the rebuild
  before the commit. After it: snapshots, stale-snapshot removal, the new
  cache, then the legacy files. A process crash before the commit changes
  nothing; one after it leaves the changes in the outbox, and the retry adds
  none twice. A reader without the lock that finds no baseline, then misses a
  legacy file, reads the baseline the migrating writer has committed.
- **A rebuild started before the last commit doesn't overwrite it.** The
  baseline records when the reading of the helper answer it was built from
  started (`read_at`). A rebuild whose reading started earlier builds in
  memory and writes nothing, as a caller without the lock does. This orders
  readings by when they started, by the wall clock: a reading that started
  later but saw the files first can still commit the older view, until the
  next refresh corrects it. A stored stamp in the future, left by a clock
  set back, is ignored, so it can't block commits. Deleting the cache first made this needed: a
  winner that commits and dies before its new cache would otherwise let a
  waiter holding an older answer undo the commit and append a spurious
  reverse change. A caller without the lock still writes nothing and reports nothing.
- **The outbox (OB4, OB7).** `{"next", "acked", "entries"}`, each entry
  `{"seq", "at", "change"}`, one per change in the order `refresh` returns
  them. The entries are one run that ends at `next - 1`, so a hole is
  reported as damage, not read as `lost == 0`. A seq is never reused while `baseline.json` survives (see the known
  limits). At most `OUTBOX_LIMIT` (1000) entries are
  kept; past it the oldest drop, and `lost` says how many.
- **The drain (OB5, OB6).** `index.pending(paths)` reads without the lock.
  `index.ack(paths, through)` drops entries up to `through` under the rebuild
  lock, returns False without the lock, does nothing at or below `acked`,
  and raises `ValueError` past the last seq. Delivery is at least once, so a
  consumer keys on `seq`, and on `at` as well across a lost baseline (below). The outbox has one drainer: if U5 and U6 both need
  the changes, it fans them out. `Refresh.changes` is unchanged.
- **Format and migration (OB8).** `BASELINE_FORMAT = 2`; `FORMAT = 1` stays
  for the cache and snapshots. With no `baseline.json`, the legacy files are
  read through their old checks, and deleted at the next commit. A legacy
  file beside a baseline is ignored. B16 holds: no baseline and no legacy
  published list still means the snapshots stand in. An unknown format, a
  damaged section or a bad outbox entry raises `IndexUnavailable`, on a cache
  hit too.
- **No non-finite numbers (OB9, N3).** A hold's removal time and an entry's
  time must be finite numbers, not bools, and seqs are ints. Every write
  refuses a non-finite number before the replace, as `IndexUnavailable`.
- **A cluster whose declaration holds a non-finite number fails, as a
  hand-edited one does,** instead of failing every write (the residual
  kodhama-pm sent into the build). Whether the real helper can emit one is
  not confirmed: it isn't released, and TOML and `json.loads` both allow one.
  Failed in `_problem`, that cluster falls back to its snapshot or comes back
  unknown, and the clusters below it are stale through it, as below any
  failing cluster. A check in `mycelium.clusters` would fail the whole
  helper answer instead.
- **B07–B09 and B13 are closed** by the outbox, as kodhama-pm ruled on
  2026-11-25: a write that fails after the commit, a caller that dies before
  it reads the changes, a retry that returns none, and a race winner that
  dies before it reports. Each is pinned in `tests/test_index.py`, and so
  are B06 (a write that fails before the commit, then a retry) and B10 (a
  waiter that reuses the winner's rebuild and reports nothing twice), which
  the U4c plan left unpinned for this story.

Known limits:

- An older build run after this one finds no `holds.json`, so holds are lost
  and snapshots stand in for the names. The index is unreleased, so only dev
  machines are exposed.
- A lost `baseline.json` restarts seqs at 1, so a consumer keys on
  `(seq, at)` or resets its cursor when `next` falls. An ack from before the
  loss can then drop new entries, since `ack` checks only the current `next`.
- Holds, names and the outbox share one file: a damaged `baseline.json`
  stops every refresh, and deleting it to recover loses all three.
- The ordering holds against a process crash. Files are replaced without an
  fsync, as before this change, so after a power loss what survives depends
  on the file system.

**2026-12-03 entry: corrections to the 2026-12-02 entry (GRO-71 residuals,
carried by GRO-82).** The Residuals section of mycelium#9's pull request
listed five places where that entry says too much or too little; GRO-71
comment `f7926958` sent them to this story. The 2026-12-02 entry stays as
written above.

- **A future stamp blocks less than it says, but still holds refreshes.**
  "A stored stamp in the future, left by a clock set back, is ignored, so it
  can't block commits" holds for the commit guard only. Read it as: "is
  ignored by the commit guard; a future stamp on the cache can still hold
  refreshes on the old index until the clock catches up". A cache whose
  `read_at` is later than a refresh's own reading is served to it, from
  another answer of the helper's too.
- **A drainer's cursor across a lost baseline.** Besides `next` falling, a
  drainer treats the outbox's `acked` falling below its own last ack as a
  lost baseline, since `next` can grow back past its old cursor.
- **A crash before the commit.** "A process crash before the commit changes
  nothing" should add: "but the deleted cache, which the next call rebuilds".
- **The superseded lines.** Two more earlier lines are superseded and stay
  above as written: the location of holds, "holds in
  `state/index/holds.json`" (in "Where the files live"), and that of the
  published names, "in `state/index/published.json`" (in "Names the last
  rebuild published are kept in state"). Both now live in
  `state/index/baseline.json`.
- **What `pending` returns.** `index.pending(paths)` returns the outbox:
  `next`, `acked`, the entries, and a computed `lost`, the count of changes
  past `acked` that were dropped at the limit unread. Each entry's `at` is the
  time of the refresh that appended it.

**2026-12-10 entry: index follow-ups (GRO-86) and no symlinks on reads
(GRO-90).** Hub plan `areas/agent-comms/plans/2026-12-10-gro-86-index-follow-ups.md`
at hq `d016977`, with the lead's rulings in GRO-86 comment `097576f2` (D1 to
D5 below). GRO-90 was ruled in its comment `abea9aad`. The entries above stay
as written. This one supersedes, by name: the 2026-12-03 correction "A future
stamp blocks less than it says, but still holds refreshes"; the 2026-12-02
known limit that an ack from before a lost baseline can drop new entries; the
2026-12-02 known limit that files are replaced without an fsync; and, in the
2026-12-02 drain bullet, `index.ack(paths, through)` and "raises `ValueError`
past the last seq"; and the 2026-11-01 line "A caller holding an older answer
uses a newer cache rather than overwrite it" (in "Where the files live"), which
no longer holds when the clock is set back below the newer cache's stamp (D1 a,
below). The 2026-12-02 advice to key on `(seq, at)` and the
2026-12-03 drainer's-cursor rule stand.

- **A cache stamped in the future no longer holds refreshes (D1 a).** A
  waiter takes another answer's cache only when its `read_at` is after the
  waiter's own reading and not after now, the rule the commit guard already
  follows. This reopens one window, as GRO-86 warned. Say a winner commits and
  writes its cache while a waiter holds an older reading, and the clock is then
  set back below the winner's stamp. The waiter can't take that cache, so it
  commits its older view. The next refresh undoes it with a reverse pair of
  changes. A hold the winner made comes back with its removal time re-stamped
  from the set-back clock and its `told` cleared, and until that refresh the
  name reads as published. The lock timeout doesn't bound the waiter's
  reading: one suspended before it asks for the lock can hold any age. Pinned
  by `test_the_older_answer_window_the_cache_bound_opens_heals_at_the_next_refresh`.
- **An ack names the entry it read (D5 b).** `index.ack(paths, through, at)`
  takes the `at` of the entry at `through` as `pending` showed it. It raises
  `StaleAck`, a `ValueError`, when the outbox no longer holds that entry with
  that `at`: the baseline was lost, or an older copy came back, and the seq
  was given out again with a new `at`, or the limit dropped it. This is also
  what an ack past the last seq now raises. A consumer reads `pending` again.
  An ack at or below `acked` still does nothing, whatever its `at`. Nothing new
  is stored, and `BASELINE_FORMAT` stays 2. After a refusal for a dropped entry,
  `lost` also counts entries the consumer had already read. Its `(seq, at)` key
  tells them apart.
- **When `at` can collide.** `at` is the `now` of the refresh that appended the
  entry: the wall clock, unless the caller passes `now`. Two refreshes given the
  same `now` append entries with the same `at`, and an ack can't tell a
  regrown seq from the original. The CLI passes none.
- **baseline.json is fsynced (D2 a).** The commit fsyncs the new file before its
  replace, and its folder after. A rebuild also fsyncs the cache folder after
  deleting the cache, before the commit. The order above (OB2) now holds past an
  OS crash. Snapshots and the cache are not synced. The cache is rebuilt from
  the clusters, and so is a snapshot while its cluster validates. A snapshot an
  OS crash rolls back or damages leaves a cluster that fails afterwards with an
  older last-good view, or none: its names stay routable, with their manager
  unknown. As in the store, there's no `F_FULLFSYNC`, and power loss is not a
  goal. A folder fsync that fails after the replace raises `IndexUnavailable`
  saying the file was replaced. The retried ack is then a no-op.
- **No symlinks on reads (GRO-90, D4 a).** The index opens its files with
  `O_NOFOLLOW`. Before it reads the state, last-good or cache folder, it checks
  that folder as writes already did. A symlinked `baseline.json`,
  `holds.json` or `published.json` is refused with `IndexUnavailable`, and so is
  a symlinked folder. A symlinked cache is a miss, and a symlinked snapshot is
  skipped. The rebuild replaces either with a plain file, or, for a cluster
  that fails or reads stale, removes the snapshot link, so that cluster has no
  fallback until it validates again. The link's target is never written. A
  symlink loop is refused like any other link, on Python 3.11 as on 3.13. As
  in the store, these checks catch a misconfiguration, not a same-user race: a
  folder swapped for a link between the check and the open is followed. "Like the store, the index refuses a symlink below
  the XDG folder" (the 2026-11-01 decision) now holds for reads too.
- **Cluster and revision on outbox entries are deferred to hub U6 (D3 a).**
  GRO-53, which consumes them, carries the need. Entries written before then
  lack both fields.
- **GRO-86's test gaps are pinned:** `_write`'s refusal of a non-finite number,
  an ack whose commit fails, and each type check in a change's record. The
  `OUTBOX_LIMIT > 0` guard, dead in production, is gone.
