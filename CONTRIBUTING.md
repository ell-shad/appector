# Contributing

Appector's source repository is public. Contributions should be proposed as
pull requests against `main`.

## Branding

The hicolor application icons are in `assets/icons/hicolor/`. The GitHub
repository social-preview image is `assets/github-social-preview.png`; upload
it in the repository's **Settings → General → Social preview** page. The
desktop icon is installed with the Debian package and referenced by the
desktop entry and About dialog.

## Development setup

Use a Debian-based development machine or disposable VM with Python 3,
PyGObject, GTK 4, libadwaita, and GdkPixbuf introspection packages installed.
Run the app with `python3 run.py`.

## Before submitting changes

Run the automated tests and packaging checks:

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q appector
sh -n scripts/build-deb.sh
./scripts/build-deb.sh
lintian --pedantic dist/appector_*_all.deb
```

For a visual check of a page without screenshot tooling, render the
live widget tree to a PNG: `python3 scripts/gtk_snapshot.py out.png`
(the default scenario is the storage-health page; see the script's
docstring for adapting it).

Do not run destructive package operations on a daily-use machine. Use a
disposable VM for installation/removal integration tests. Do not commit
credentials, local logs, installed-app exports, build products, or user data.

## Releases

The app version in `appector/__init__.py` is the source version. Use a matching
`v<version>` tag only after release approval, the `public-release` environment
has a required reviewer, and the release-integrity policy has been configured.
The release workflow publishes to this repository using GitHub's automatically
provided Actions token; no publishing PAT should be added.

### The release register

Every pull request merged into `main` is recorded in
`.github/release-register.json` on the **`release-register` branch** by the
**Release register** workflow, which classifies it from its labels first and
its title second (`scripts/auto_release.py classify`):

> Why a branch: the repository's *Project main* ruleset requires every
> change on `main` to arrive through a pull request and has no bypass
> actors — a workflow appending one JSON line per merge could never push
> there. The ruleset covers only `refs/heads/main`, so the register
> accumulates on its own branch; `main` keeps the seed file (the history
> before the register existed) as the fallback a first run reads when the
> branch does not exist yet.

| Kind          | From                                                     | Counts toward a release |
| ------------- | -------------------------------------------------------- | ----------------------- |
| `feature`     | `enhancement` label, or an `Add …` / `feat …` title       | yes, substantive        |
| `gui`         | `gui` label (or `ui` / `design` / `accessibility`)        | yes, substantive        |
| `serious-fix` | `serious` label, or a fix title naming a crash, hang, data loss, dead feature, … | yes, substantive |
| `fix`         | `bug` label, or a `Fix …` title                           | yes                     |
| `docs`        | `documentation` label, or a `Docs …` title                | no                      |
| `chore`       | anything else (`ci`, `test`, `refactor`, unrecognised)    | no                      |
| `release`     | a `Release …` title                                       | no                      |

Label pull requests before merging them: classification decides whether the
automatic release counts the change, and an unrecognised title is a `chore`
that never counts. The workflow also applies the matching label to the merged
pull request so the classification stays visible. If a record run fails,
re-run it — or dispatch the workflow with the pull request's number, title
and merged-at — and the idempotent append backfills the entry.

### Automatic releases

The **Automatic release** workflow runs every Monday (and on manual
`workflow_dispatch`) and cuts a release when, since the last `v*` tag, at
least **three** qualifying changes (`feature`, `gui`, `fix`, `serious-fix`)
have merged **and** at least one of them is substantive (`feature`, `gui` or
`serious-fix`) — all within the last seven days. Any feature or GUI change in
the batch bumps the minor version; a fixes-only batch bumps the patch
version.

It then opens a release pull request (`release/auto/v<version>`) that
updates `__version__`, `CHANGELOG.md`, the AppStream metainfo and
`SECURITY.md`, waits for that pull request's checks, merges it, tags the
merge commit, and dispatches both publish workflows on the tag. Every step
is idempotent — re-running the workflow resumes wherever the last run
stopped (an open release pull request is waited on, an existing tag is not
recreated, a published release is not dispatched again).

Two GitHub platform details are worth knowing:

- A pull request opened by the Actions token starts its checks in an
  **approval-required** state: someone with write access must click
  *Approve workflows to run* in the pull request's merge box (one click per
  release pull request; this repository allows no PAT). The workflow waits
  up to an hour, then fails with that instruction — a re-run resumes.
- The publish workflows are *dispatched* on the tag instead of triggered by
  its push, because a token-pushed tag triggers no `push` events. The
  `public-release` reviewer still approves every actual publish.

`scripts/auto_release.py` holds the classification, threshold and metadata
preparation logic (`record`, `classify`, `decide`, `prepare`), covered by
`tests/test_auto_release.py`. A manual run with **dry_run** checked only
prints the decision — and prepares the metadata in the runner's workspace —
without opening a pull request.
