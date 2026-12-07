---
id: 23
slug: folder-tree-fewer-requests
status: draft
branch:
created: 2026-12-07T10:54:40-08:00
concluded:
pr:
---

# List a folder tree in fewer requests

## Plan

### Goal

`walk_tree` lists a folder tree with one `files.list` request for each folder, one
after another (`gdrives/files.py`: `walk_tree` calls `list_children`, which calls
`paginate_files`). A tree of n folders costs at least n round trips, however few files
it holds, and `gdrives ls --depth`, `gdrives download`, and any caller that maps a tree
wait on all of them. This plan finds the listing strategy that needs the fewest
requests and puts it behind `walk_tree` without changing what it yields.

It starts with a measurement, since the candidates trade requests against each other
in ways only the live API can settle.

### Today

- `list_children` asks for `'<folder id>' in parents and trashed = false` with
  `corpora="allDrives"`, 1000 items a page.
- `walk_tree` is a generator: it lists a folder, yields each child folders-first, and
  recurses into a folder before yielding its next sibling. It stops at `depth`, and it
  does not descend into a folder that is one of its own ancestors.
- Both callers materialize it at once: `gdrives/listing.py`, `collect`, and
  `gdrives/download.py`, `run`. Path resolution (`gdrives/resolve.py`) uses
  `list_children` directly, one folder at a time, and is not part of this plan.
- `paginate_files` raises `IncompleteSearchError` when a page reports
  `incompleteSearch`.

### What must not change

1. The sequence `walk_tree` yields: the same `WalkItem` values in the same order
   (folders first, then by name without regard to case, then by exact name, then by
   ID, depth-first). `download --skip-existing` relies on that order.
2. `depth`: nothing below the limit is requested, not only not yielded.
3. A folder that contains itself is yielded once with `cycle=True`, with the warning.
4. An incomplete search raises. A listing that may be short is never returned.
5. An item with two parents inside the tree appears under each.

### Candidates

| | Strategy | Requests for a tree of n folders | To find out |
|---|---|---|---|
| A | Several parents in one query: `('a' in parents or 'b' in parents ...) and trashed = false`, with `parents` in the fields. Fetch one level at a time, then emit depth-first from the collected map | about one for each batch of folders on each level, plus pages | How many `in parents` clauses one query accepts, and whether a long query is slower or is refused |
| B | Narrow the corpus: when the root is in a shared drive, ask with `corpora="drive"` and its `driveId`, not `allDrives` | n, each faster | How much faster a request is, and whether `incompleteSearch` can still occur |
| C | One listing of the whole shared drive (`corpora="drive"`, `trashed = false`), the tree built locally from `parents` | items in the drive / 1000 | Where it wins: it is wasted when the tree is a small part of the drive |
| D | A batch request (`new_batch_http_request`) carrying one level's listings | one round trip a level, n calls against the quota, plus a follow-up for every listing that pages | The batch size the Drive API accepts, and how a failed part is retried |
| E | The per-folder requests, several at a time on threads | n, in less time | Whether it is worth a second HTTP object for each thread, which the client needs |

A and B combine, and so do B and D. C is an alternative to the rest.

### Steps

#### 1. Measure

- Write a script in this plan's directory that builds a synthetic tree in a test drive
  (a few hundred small files in 50 to 100 folders, four levels deep, with one folder of
  more than 1000 files so that paging is exercised), walks it with each candidate, and
  prints requests, seconds, and whether the sequence equals the current walker's.
- Run it against a My Drive folder and a shared drive, since the corpus differs.
- Record the table in the Log, with the largest query candidate A accepted and the
  batch size candidate D accepted.
- The live tests' service account and environment variables are the ones the
  `integration` marker already uses. The script removes what it created.

#### 2. Choose

Pick by these rules, in order:

1. The sequence is identical on every measured tree.
2. Requests fall by at least half on the synthetic tree.
3. Among those, the fewest moving parts: A before D before E.

If no candidate passes rule 2, close the plan with the measurements and change nothing.
B is taken on its own merits if it is faster and passes rule 1, whatever else is
chosen.

#### 3. Implement behind `walk_tree`

- `walk_tree` keeps its signature and stays a generator. It may fetch a level, or the
  whole tree, before its first yield.
- The per-folder walk stays in the tests as the reference: a property-style test builds
  random small trees on a fake Drive (duplicate names, a name differing only by case,
  an empty folder, a cycle, an item with two parents, a depth limit at every level) and
  asserts both walkers yield the same sequence.
- A test counts requests on a fixed fake tree, so a later change that brings back one
  request a folder fails.
- With candidate A: the fake must answer an `or` of `in parents` clauses, the code
  splits a level into queries no longer than the measured limit, and `parents` on each
  returned item decides which listed folders it belongs under.
- `list_children` keeps its behavior for path resolution and for callers outside the
  package.

#### 4. Docs

- `docs/drive-api.md`: how a tree is listed, and what it costs in requests.
- `CHANGELOG.md`, `[Unreleased]`: under *Changed*, with the measured difference.

### Risks

- A query limit that is undocumented can change. The code splits by a constant set
  below the measured limit, and a refused query falls back to one folder a request for
  that batch.
- Fetching a level before yielding makes the first item arrive later. Both callers
  materialize the walk, so neither notices; say it in the docstring for a caller that
  streams.

### Out of scope

- Path resolution, which lists one folder for each path segment.
- Caching a listing between runs.
- Retrying a failed request, which is plan 022.

### Order

Step 1, then the choice recorded in the Log, then steps 3 and 4. One branch and one PR.
Plan 022 is independent, and landing it first means the new requests are retried from
the start.
