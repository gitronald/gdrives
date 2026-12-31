---
id: 22
slug: retry-drive-reads-and-timeouts
status: done
branch: feature/022-retry-drive-reads-and-timeouts
created: 2026-12-07T10:54:40-08:00
concluded: 2026-12-13T15:39:00-08:00
pr: https://github.com/gitronald/gdrives/pull/86
---

# Retry Drive reads, and a timeout, as Sheets reads are retried

## Plan

### Goal

A Sheets read that meets a 429 or a 5xx is retried up to five times with backoff
(`gdrives/sheets/retry.py`, `with_retry`). A Drive read that meets the same answer fails
on the first one, and so does any call, Sheets or Drive, that times out or loses its
connection. A long job that lists a folder tree, resolves paths, and exports a few files
makes hundreds of Drive reads, and one transient failure among them ends it.

This plan retries the Drive and Docs reads as the Sheets reads are retried, and retries
a transport failure (a timeout, a dropped or refused connection) for every call that is
safe to repeat.

### Today

- `with_retry` catches `googleapiclient.errors.HttpError` only, for the statuses it is
  given: `IDEMPOTENT_STATUSES` (429 and the 5xx) for reads and range overwrites,
  `RATE_LIMIT_STATUSES` (429) for calls that add something.
- It is called by the Sheets value wrappers (`gdrives/sheets/values.py`) and by
  `gdrives/revisions.py`. Nothing else uses it.
- A transport failure is not an `HttpError`, so it is never retried, inside
  `with_retry` or outside it. The API client can retry these itself
  (`execute(num_retries=...)`), and `gdrives` passes that only for upload chunks
  (`gdrives/upload.py`). The client's HTTP timeout is 60 seconds.
- These reads run with one attempt:

  | Call | Where |
  |---|---|
  | `files.list`, each page | `gdrives/files.py`, `paginate_files` (behind `list_children`, `find_named`, `list_shared_with_me`, `walk_tree`, and path resolution) |
  | `files.get` | `gdrives/files.py`, `get_file_metadata` (behind `get_folder` and `mv`'s `get_metadata`); `gdrives/drives.py`, `fetch` |
  | `drives.list`, each page | `gdrives/drives.py`, `fetch` |
  | `files.export` | `gdrives/export.py`, `export_file` |
  | `files.get_media`, each chunk | `gdrives/download.py`, `download_file` |
  | `documents.get` | `gdrives/docs.py`, `pull_document` |

- `RetryNotice.status` is an `int`, and `print_retry` says `Sheets API returned ...`.
- The Sheets commands print each wait (`gdrives/sheets/commands.py` enters
  `retry_notices()`). The other commands enter nothing, so a wait there would be
  silent.

### Decisions

1. **One retry helper for the package.** `with_retry` moves to `gdrives/retry.py`.
   `gdrives.sheets.retry` and `gdrives.sheets` keep exporting every name they export
   now, since those are public.
2. **A transport failure is retried only where a 5xx is.** A request that timed out may
   have been applied, the same as one answered with a 5xx. So the reads and range
   overwrites retry it, and the calls that pass `RATE_LIMIT_STATUSES` do not.
3. **A transport failure gets three attempts, a status five.** Each timed-out attempt
   has already waited the client's 60 seconds. Three attempts bound one call at about
   three minutes, where five would be over five.
4. **A page is retried, not a listing.** `paginate_files` retries the page that failed
   with the same page token, so a long listing does not start over.
5. **The writes are out of scope.** `files.update` (`mv`), `documents.batchUpdate`,
   `documents.create`, and the upload keep what they have. The upload already retries
   its chunks.

### Changes

#### 1. Move the helper

`gdrives/retry.py` holds `with_retry`, `RetryNotice`, `OnRetry`, `retry_notices`,
`print_retry`, and the two status sets. `gdrives/sheets/retry.py` re-exports them.
No behavior changes in this step.

#### 2. Retry transport failures

- `with_retry` gains `transport: bool = True` and `transport_attempts: int = 3`. With
  `transport` set it also catches the failures the API client itself counts as
  transient: `TimeoutError`, `ConnectionError`, `ssl.SSLError`, and
  `httplib2.ServerNotFoundError`. Read the list off the installed client's
  `googleapiclient.http._retry_request` when implementing, and say in the docstring
  where it came from.
- The two counts are kept apart: a call that met two 503s and then a timeout has used
  two of five and one of three.
- The Sheets wrappers that pass `statuses=RATE_LIMIT_STATUSES` also pass
  `transport=False`.
- `RetryNotice.status` becomes `int | None`, None for a transport failure, and the
  notice gains `error: str = ""`, the exception's class name. `print_retry` says
  `Google API returned 503; retrying in 2s (attempt 2 of 5)` or
  `Google API request failed (TimeoutError); retrying in 2s (attempt 2 of 3)`.

#### 3. Wrap the reads

Each call in the table above goes through `with_retry` with the default statuses.

- `download_file`: wrap each `next_chunk()`. The downloader keeps its own position, so
  a retried chunk resumes where the last complete one ended. Confirm that in a test
  before relying on it, and fall back to `next_chunk(num_retries=...)`, as the upload
  does, if a retried call repeats bytes.
- `export_file`: the export is one request that returns the whole content, so a retry
  repeats it.
- `gdrives/revisions.py` already calls `with_retry` and now gets the transport retry
  for its reads. Check each of its three call sites against decision 2, and pass
  `transport=False` at any that is not safe to repeat.

#### 4. Say each wait in every command

`gdrives/cli.py`, `_cli_errors`: enter `retry_notices()` beside
`announcing_credentials()`, so `ls`, `download`, `export`, `mv`, `show-drives`, and the
Docs commands print a wait as the Sheets commands do. The Sheets commands' own block
nests inside it and still wins.

#### 5. Tests

- `tests/test_sheets_retry.py` moves its subject to `gdrives.retry` and keeps one test
  that the old import paths still resolve.
- Transport: a `TimeoutError` then success returns the value and waits once; three in a
  row raise the last; `transport=False` raises the first; the two counts are separate;
  the notice carries `status=None` and the class name.
- Each wrapped read, with the fakes its module's tests already use: a 503 then success,
  and for `paginate_files` a 503 on the second page that is retried with the second
  page's token and returns every item once.
- `download_file`: a failure between chunks produces a complete file with no repeated
  bytes.
- CLI: a wait is printed to stderr from `ls`.

No test sleeps: each passes `sleep` or replaces it, as the retry tests do today.

#### 6. Docs

- `README.md`: the module tree (`retry.py` at the top level) and one paragraph on what
  is retried.
- `docs/drive-api.md`: the same, by call.
- `CHANGELOG.md`, `[Unreleased]`: under *Changed*, since a read that used to fail at
  once now waits, and `RetryNotice.status` can be None.

### Out of scope

- Retrying the writes named in decision 5.
- A retry for the token refresh in `gdrives/auth.py`.
- A configurable timeout for the API client.

### Order

Steps 1 to 6 in order, one branch and one PR. Step 1 is its own commit.

## Log

- **2026-12-13T12:27:35-08:00** — Activated.
  - Branch: `feature/022-retry-drive-reads-and-timeouts`
  - Base: `dev` at `36f899e`
  - Worktree: `.worktrees/022-retry-drive-reads-and-timeouts`
  - PR: pending
- **2026-12-13T12:39:00-08:00** — PR opened: https://github.com/gitronald/gdrives/pull/86
- **2026-12-13T12:39:01-08:00** — Work done, steps 1 to 6 (dev not moved since activation, so no merge of the base).
  - Step 1 is its own commit. The tests that replaced the sleep by the old module path now name `gdrives.retry`; one test checks the old import paths
  - Transport failures: the list was read off `googleapiclient.http._retry_request` in the installed client. Beside the four classes the plan names, the client also retries an `OSError` whose errno is a timeout or a lost or refused connection (`ETIMEDOUT`, `EPIPE`, `ECONNABORTED`, `ECONNREFUSED`, `ECONNRESET`), so `with_retry` does too. The wait grows with the retries made so far of either kind
  - `download_file`: a test runs the real `MediaIoBaseDownload` over a fake transport. A 503 or a timeout on the second chunk asks for the same byte range again and the file comes out whole, so each `next_chunk()` is wrapped and the `num_retries` fallback was not needed
  - `revisions.py`: its three call sites (`revisions.list`, `revisions.get`, the export-link GET) are reads, so all keep the transport retry
  - `print_retry` now says `Google API returned ...` for every command, the Sheets ones included; six Sheets command tests asserted the old wording and were updated
  - Checks: ruff, ruff format, and pyrefly pass. The full suite ran once with 3944 passed and those six wording failures; after the fix the three affected modules pass (131 tests). The full suite was not run again after that one-string change
  - Not verified against the live API: every test uses fakes
- **2026-12-13T12:39:03-08:00** — Implemented: 5 commits ahead of `dev`.
- **2026-12-13T12:48:11-08:00** — Correction to the entry above: the full suite was rerun after the wording fix. At that commit 3950 tests passed and 1 was skipped (the live test), but coverage was 99.98%, under the required 100%: one branch in `_is_transport_failure` could not be reached, since `with_retry` handles an `HttpError` before it asks. That branch is removed. Rerun: 3950 passed, 1 skipped, coverage 100.00%; ruff, ruff format, and pyrefly pass.
- **2026-12-13T12:52:08-08:00** — Correction on verification: the entries above say every test uses fakes and count one skipped live test. The new tests do use fakes, but each full-suite run also ran the repo's live integration tests (Sheets, Docs, and Drive revisions) against the configured test files, because a service account and the test file ids were present; only the binary-file revision test skipped. They passed in each run, so the wrapped Sheets and Docs reads and the revision reads did run once against the live API. No retry was forced there: the retry paths themselves are verified only with fakes.
- **2026-12-13T15:42:34-08:00** — Full code review of the PR before the close. Six points were confirmed.
  - Review follow-up, fixed with tests in `share one download loop that never retries a write`: wrapping the downloader's `next_chunk` in `with_retry` could silently drop a chunk, because the client counts a chunk as received before it writes it and an error from the output file's `write` (a timeout or a broken pipe on a network or synced mount) reads as a transport failure. A probe gave `AAAACCCC` for `AAAABBBBCCCC`. The chunk loop is now one helper, `download_media`, whose sink keeps a write error out of the retry and re-raises it as it was. The binary revision download, which had its own copy of the loop with no retry, uses the same helper.
  - Also fixed: the conditional format rules read was the one Sheets read outside `with_retry` (`retry the conditional format rules read`, with a test); the `list_revisions` docstring names the transport retry; and the `Flaky` test double lives once in the shared test helpers.
  - Conscious no-ops: every `ssl.SSLError` is retried, a failed certificate check included, as the client's own list does; and the transport retry sits on top of httplib2's own connection retry, so a refused connection is tried more times than the notice counts.
  - Checks: ruff, ruff format, pyrefly, pytest (not integration) 3916 passed, coverage 100%. No call was made to the API.

## Retrospective

- "Safe to repeat" was decided per request, and that was right for the
  reads. It was wrong for the download loop, where the thing repeated is not
  a request but a step of a stateful object that moves its position before
  it writes. The retry wrapped a call whose failure could come from the
  local file as well as the network.
- The review found it by reading the client's source for the order of two
  statements. A retry around someone else's method needs that reading before
  it is written, not after.
- Two copies of the chunk loop had already drifted by the time the retry was
  added to one of them. Sharing the loop fixed the missed call and removed
  the place the next miss would have happened.
- The plan listed its call sites in a table, and the two reads it missed
  were the two not in the table. A grep for every `.execute(` and every
  `next_chunk` gives the full list; the table should have been made from it.
- Nothing here was run against the API. The write-failure case in
  particular is shown with a fake file object, not a real mount.
