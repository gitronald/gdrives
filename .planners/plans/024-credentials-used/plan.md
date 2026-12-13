---
id: 24
slug: credentials-used
status: done
branch: feature/024-credentials-used
created: 2026-12-07T10:54:40-08:00
concluded: 2026-12-13T15:37:04-08:00
pr: https://github.com/gitronald/gdrives/pull/88
---

# Say which credential a service was built with

## Plan

### Goal

`authenticate` tries OAuth, then a service account key, then Application Default
Credentials, and returns whichever served. `describe_credentials` says which one that
will be, from local files alone. The two can disagree: a cached OAuth token that loads
and looks refreshable is described as OAuth, and when Google refuses the refresh,
`authenticate` goes on to the service account. A job with no terminal attached then
reads and writes as another identity than the one it set out with.

Inside `announcing_credentials()` that is said on stderr. Nothing a program can read
records it. A caller that wants to note in its own run record which identity its writes
were made as has to reach into the built service's private attributes. This plan gives
it a public answer.

### Today

- `gdrives/auth.py`, `authenticate`: knows which branch returned the credentials and
  says so only by printing, and only when a refresh was refused inside an
  `announcing_credentials()` block.
- `authenticate_oauth` calls `_say_refused(token_path)` when a refresh raises
  `RefreshError`. The count it keeps lives on the announcing block, so outside a block
  a refusal leaves no trace.
- `_credentials(scopes, force)` is cached for the life of the process, one entry for
  each scope set, and is private. `build_drive_service`, `build_sheets_service`, and
  `build_docs_service` go through it.
- `describe_credentials` returns a `CredentialInfo` (`kind`, `consent`, `refresh`,
  `identity`, `source`, and the discovery fields). It is a prediction and makes no
  network call.
- The class of the credentials object does not settle the kind: Application Default
  Credentials can be a user credential of the same class OAuth gives.

### Decisions

1. **Record the branch, not the class.** `authenticate` is the one place that knows
   which of its three sources served, so it records that. Nothing is inferred from the
   credentials object afterwards.
2. **The answer is by scope set,** as the credentials cache is. A process that built a
   read-only service and a write service may have a different credential for each.
3. **The same `CredentialInfo`,** so a caller prints it with `credential_line` and
   compares it with `describe_credentials()` without a second type.
4. **No network call.** An OAuth token names no account locally, so `identity` stays
   None for OAuth, as it is in `describe_credentials`.
5. **Nothing secret is held:** kind, identity, and the path of the source file, as
   `CredentialInfo` already promises.

### Changes

#### 1. Record what `authenticate` returned

- A refused refresh is counted whether or not an announcing block is open. The print
  stays inside the block.
- `authenticate` builds a `CredentialInfo` for the branch that returned:
  - OAuth: `kind="oauth"`, `source` the token file that served, or the client secrets
    file after a consent, with `consent` and `refresh` saying what happened on the way.
  - Service account: `kind="service_account"`, `identity` the key's `client_email`,
    `source` the key file.
  - ADC: `kind="adc"`, and `identity` the credential's `service_account_email` when it
    has one.
- `CredentialInfo` gains `refused: tuple[Path, ...] = ()`, the token files whose
  refresh Google refused on the way to this credential, left out of equality as the
  other discovery fields are. It also gains a `fallback` property: True when `kind` is
  not `"oauth"` and either `refused` is not empty or `consent_skipped` is set. That is
  the case a caller most wants to catch: OAuth was meant, and something else served.
- `authenticate` keeps returning the credentials object. The info goes to a private
  registry keyed by the scope set, written by `_credentials` beside its cache so the
  two have one lifetime.

#### 2. A public reader

```python
def credentials_used(scopes: list[str] | None = None) -> CredentialInfo | None: ...
```

- Returns the info recorded for `scopes` (the read-only Drive scope when None), or
  None when no service has been built with that scope set in this process.
- Makes no call and starts no authentication.
- Exported from `gdrives.auth` and described next to `describe_credentials`: one says
  what will be used, the other what was.

#### 3. Tests

In `tests/test_auth.py`, with the fixtures that module already has (`oauth`,
`dead_token`, and those beside them):

- Each branch records its kind, identity, and source.
- A cached token whose refresh raises `RefreshError`, with a service account key
  present: `credentials_used` reports the service account, `refused` names the token
  file, `fallback` is True, and `describe_credentials` for the same scopes still says
  OAuth. This holds outside an announcing block as well as inside one.
- A refresh that succeeds: OAuth, `refresh` True, `fallback` False.
- Two scope sets with different credentials are reported apart.
- Before any service is built, the answer is None.
- Clearing the credentials cache clears the registry, so tests do not leak into each
  other. Give the pair one reset the test fixtures call.
- A `CredentialInfo` built without the new field equals one built before this change.

`gdrives.testing.patch_sheets_service` hands out a fake service without
authenticating, so `credentials_used` is None under it. Say so in its docstring.

#### 4. Docs

- `README.md`, the authentication section: `credentials_used` beside
  `describe_credentials`, with the fallback case as the example.
- `docs/setup-oauth.md` and `docs/setup-service-account.md`: one line each on how a
  job can check which credential it ran with.
- `CHANGELOG.md`, `[Unreleased]`: under *Added*.

### Out of scope

- Naming the account behind an OAuth token, which needs a network call.
- A way to forbid the fallback. `force=True` already makes the credentials OAuth or
  nothing.
- A command that prints the answer. `gdrives login` prints the credential the commands
  will use.

### Order

Steps 1 to 4 in order, one branch and one PR.

## Log

- **2026-12-13T12:39:16-08:00** — Activated.
  - Branch: `feature/024-credentials-used`
  - Base: `dev` at `c51e9f6`
  - Worktree: `.worktrees/024-credentials-used`
  - PR: pending
- **2026-12-13T12:52:32-08:00** — PR opened: https://github.com/gitronald/gdrives/pull/88
- **2026-12-13T12:52:32-08:00** — Implemented. `gdrives.auth.credentials_used(scopes=None)` returns the `CredentialInfo` of the credentials last served for a scope set, and `CredentialInfo.refused` lists the credential files that were passed over on the way, with a `fallback` property that is true when there were any.

  - The record is made inside `authenticate`, through a context variable the refusal notices write to, so it is kept whether or not the notices are being printed, and a test that replaces `auth.authenticate` still works.
  - `_forget_credentials()` clears the cache and the record together; the test fixtures use it.
  - Checks: ruff, ruff format, and pyrefly pass. Suite without the live tests (`-m "not integration"`): 3896 passed, 43 deselected, coverage 100.00%.
  - A first full run, with the repo's live integration tests included because credentials were present, had 3937 passed and 1 failed: `test_revisions_integration.py::TestSpreadsheetRevisions::test_lists_and_downloads_the_newest_as_xlsx`, where `revisions.get` answered 404 "Revision not found" for a revision `revisions.list` had just returned. Two other full runs were writing to the same test spreadsheet at that moment, which is the likely cause; the test reads revisions and does not touch this change. It was not rerun live.
  - `credentials_used` itself is verified with fakes only, not against live credentials.
- **2026-12-13T12:52:34-08:00** — Implemented: 4 commits ahead of `dev`.
- **2026-12-13T15:42:36-08:00** — Full code review of the PR before the close. One point was confirmed.
  - Review follow-up, fixed with a test in `update credentials_used to follow cache hits`: credentials are cached by scopes and `force`, but the record behind `credentials_used` was kept by scopes alone and written only when the cache missed. After `authenticate(S)`, `authenticate(S, force=True)`, and `authenticate(S)` again, the third call returned the cached service-account credentials while `credentials_used(S)` reported OAuth. The record is now kept per cache key, and each call notes which key it served, so `credentials_used` describes the credentials most recently returned for the scopes, cache hit or not. The docstring, README, and changelog say so.
  - Checks: ruff, ruff format, pyrefly, pytest (not integration) 3897 passed, coverage 100%. No credential file was read and no call was made to the API.

## Retrospective

- A record that sits beside a cache has to be kept the way the cache is
  kept. This one was written inside the cached function and keyed more
  coarsely than the cache, so it was right on a miss and stale on a hit.
- The contract was not written down until the review asked what
  `credentials_used` describes: the last authentication, or the credentials
  the caller was just handed. Only the second is useful to a caller, and
  stating it made the fix small.
- Adding a `force` argument to `credentials_used` would have matched the
  cache key and moved the bookkeeping to every caller. Noting the key served
  on each call kept the public function as it was.
- The record is process-wide, like the cache. Per-thread use is not covered
  and was not asked for.
