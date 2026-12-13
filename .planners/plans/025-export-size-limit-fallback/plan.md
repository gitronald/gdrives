---
id: 25
slug: export-size-limit-fallback
status: done
branch: feature/025-export-size-limit-fallback
created: 2026-10-02T07:58:06-07:00
concluded: 2026-12-13T15:37:39-08:00
pr: https://github.com/gitronald/gdrives/pull/87
---

# Fall back to exportLinks when a native file exceeds the export size limit

## Plan

### Problem

`export_file` (`gdrives/export.py`) converts a native Doc, Sheet, or Slides
through `files.export`, which Drive caps at 10 MB of exported content. Past
that it returns 403 `exportSizeLimitExceeded` ("This file is too large to be
exported."), and the command fails. A Doc with a handful of pasted screenshots
crosses the cap easily: a notes doc with nine images exported to a 28 MB
`.docx`.

`gdrives download` calls the same `export_file` for native files, so it fails
the same way; its module docstring already lists "a Doc too large to export"
as an expected per-file failure. Nothing in the package can fetch such a file
today.

### Approach

The file's `exportLinks` metadata field holds one download URL per export MIME
type, and a GET of that URL with the service's credentials is not subject to
the cap. `revisions.py` already downloads revision bytes this way
(`_fetch_export_link`), on the default `drive.readonly` scope.

In `export_file`, when `files.export` raises an `HttpError` whose reason is
`exportSizeLimitExceeded`:

1. Read the file's `exportLinks` with `files.get(fields="exportLinks",
   supportsAllDrives=True)`.
2. Pick the link for the MIME type `mime_for_output` already chose.
3. Fetch it with the shared export-link fetcher and continue down the existing
   path (newline rewrite, `atomic_output`, the "Exported to" line).

Any other error, and a file whose `exportLinks` has no entry for the wanted
MIME type, re-raises the original `HttpError` unchanged.

### Key decisions

- **Fallback, not replacement.** `files.export` stays the first attempt, so
  the common case keeps its single request and its current behavior. The link
  is fetched only after Drive refuses on size.
- **One fetcher.** Move `_fetch_export_link` out of `revisions.py` to a place
  both modules import (it keeps its retry handling), rather than writing a
  second GET.
- **Fix in `export_file`.** `download` and the `export` command both go through
  it, so neither needs its own handling.
- **Say when it happened.** Print one stderr line when the fallback is taken,
  so a slow large download is not mistaken for a hang.
- **No new flags, no new scope.**

### Implementation order

1. Move the export-link fetcher to a shared module; `revisions.py` imports it.
   No behavior change; existing revision tests stay green.
2. Add the fallback to `export_file`, matching on the error reason rather than
   the message text.
3. Tests in `tests/test_export.py`: fallback taken on
   `exportSizeLimitExceeded`; another 403 re-raised without a `files.get`; a
   missing MIME entry re-raises the original error; `newline` still applies to
   a text export that came through the link.
4. One `tests/test_download.py` case: a native file over the cap downloads
   instead of landing in the failure list.
5. Update the `download` module docstring (a too-large Doc is no longer an
   expected failure), the `export` help or README note on size, and the
   changelog.

### Out of scope

- Streaming the response to disk. The fetched bytes are held in memory, as
  `files.export` results are today.
- Files Drive refuses to export for other reasons (download-restricted, no
  export format).

## Log

- **2026-12-13T12:41:28-08:00** — Activated.
  - Branch: `feature/025-export-size-limit-fallback`
  - Base: `dev` at `00ea8e8`
  - Worktree: `.worktrees/025-export-size-limit-fallback`
  - PR: pending
- **2026-12-13T12:52:03-08:00** — PR opened: https://github.com/gitronald/gdrives/pull/87
- **2026-12-13T12:52:03-08:00** — Implemented. `export_file` catches the `exportSizeLimitExceeded` refusal from `files.export`, reads the file's `exportLinks`, and downloads through the link for the same format, with one stderr line saying so. `fetch_export_link` moved from `gdrives/revisions.py` to `gdrives/export.py` and is public; `revisions.py` imports it.

  - The move and the fallback are in one commit, not two as the plan's order has it: both are in `export.py` and the move alone has no caller there.
  - Any other 403, a file with no link for the format, and a failure of the link download raise as before.
  - Checks: ruff, ruff format, and pyrefly pass. Full suite: 3931 passed, 1 skipped, coverage 100.00%. That run included the repo's live integration tests, which ran against the configured test files because credentials were present. None of them exercises a file over the 10 MB cap, so the fallback itself is verified only with fakes, not against the live API.
  - Plans 022, 024, and 025 each branch from dev. 022 and 025 both edit `export.py` and `revisions.py` (022 moves the retry helper's module), and all three edit `CHANGELOG.md` and `README.md`, so each later merge needs a merge of dev first.
- **2026-12-13T12:52:05-08:00** — Implemented: 4 commits ahead of `dev`.
- **2026-12-13T15:42:39-08:00** — Full code review of the PR before the close. Three points were raised; one led to a change.
  - Review follow-up, hardened with tests in `update export size check to read error details`: the size refusal was recognised only from the `errors` list of the error body. The reason is now also read from the entries of `details`, the newer shape of Google's errors, and a malformed body of either shape falls through to the original error. No response in the newer shape was seen; this is a guard.
  - Conscious no-ops: the export-link request has no timeout of its own and holds the body in memory, as it did before this plan when it lived in the revisions module (the service's http object carries a 60 s timeout); and a format with no export link raises the original 403 without listing the formats on offer, as the plan decided.
  - Checks: ruff, ruff format, pyrefly, pytest (not integration) 3896 passed, coverage 100%. No call was made to the API.

## Retrospective

- The fallback already existed for revisions. The work was moving it to
  where both paths could use it and deciding when the main export path may
  take it: only on the refusal that names the size limit, so any other 403
  stays the error it was.
- Recognising one refusal means reading an error body whose shape the
  service does not promise. The first version read one shape. The review
  could not produce the other, and reading both costs a few lines.
- The link download keeps the whole file in memory. For the sizes that hit
  the export limit that is tens of megabytes, which is acceptable, and it is
  the first thing to change if larger exports appear.
- The fallback has not run against a real oversize file in this work. The
  tests use made-up responses in the shape the existing revisions tests use.
