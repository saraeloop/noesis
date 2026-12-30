# Releasing noesis-core

## Owner activation

Protected main runs the qualified release workflow automatically after activation. PRs rehearse the candidate with read-only permissions. The tag, PyPI and GitHub release jobs cannot start from a PR.

1. Keep squash-only merges into protected `main`. Set the squash title to the **PR title** and use an empty body or the reviewed PR description. Require `Conventional PR title`, the current engineering checks and the candidate rehearsal. Retain independent adversarial review before merge. Use required CI checks with zero mandatory human approvals so a sole maintainer can merge. Restrict bypasses. Review changes to workflows and release scripts as privileged changes.
2. Protect `v*` and `noesis-core-v*` tags against updates and deletion. Allow the release workflow to create new tags. Set default Actions permissions to read-only. Only the tag and GitHub release jobs request contents write.
3. Check the PyPI Trusted Publisher for `noesis-core` against owner `saraeloop`, repository `noesis`, workflow `publish-pypi.yml`, environment `pypi`. Keep environment deployment restricted to the branch `main`, with no tag patterns. Remove the environment's per-deployment reviewer only after approval. No PyPI API token is required.
4. Set `NOESIS_BOOTSTRAP_TREE` to the approved release PR head's Git tree ID and `NOESIS_AUTO_RELEASE` to `qualified-v1`. This value keeps the older workflow disabled. The initial squash merge must have the exact reviewed tree and select 1.1.0. A differing tree needs a fresh rehearsal and owner approval before updating the bootstrap variable. Later versions use the reachable release history without another approval. Unset the activation variable to stop new reservations. Cancel in-flight runs separately.

## Policy

Use a Conventional Commit PR title. The merged subject drives Python Semantic Release. `fix:` increments patch, `feat:` increments minor, and `!` before the colon or a preserved `BREAKING CHANGE:` footer increments major. Use `!` for breaking squashes. Documentation, maintenance, tests and other accepted types produce no bump by default. Inner commit subjects in the squash body do not drive the decision. The highest bump since the preceding release wins.

The release version comes from the immutable `vX.Y.Z` tag on the qualified main commit. Hatch VCS calculates package metadata and the runtime reads the installed version. Fetch full history and tags for local development builds. No release commit is written back to main. Before the first reachable stable tag, the development base `1.1.0.dev0` selects `1.1.0` explicitly. The candidate comes from a clean archive of the qualified commit. Before publishing, a separate job rebuilds the actual tag without a version override and requires identical distribution hashes. No runtime dependency is added for releasing.

## Qualification and recovery

The main workflow runs PR Contracts at the same SHA without path skips. A release candidate must pass schema checks, deterministic replay, documentation validation, pre-release checks, distribution inspection, strict metadata validation, clean CLI and approval tests, and installed guidance tests. These checks require no model or experimental result.

The workflow serializes main runs. Pending runs may coalesce. A stale untagged revision cannot reserve a new version. An annotated tag binds the revision and both SHA-256 digests. A tag alone is a reservation. Only the isolated PyPI job receives OIDC permission. It downloads the missing distributions by immutable Actions artifact ID and never checks out source. PyPI rejection fails the run. The workflow checks public metadata and downloaded bytes, waits for both matching files to appear in the PyPI Simple index (bounded retries for missing entries only), installs the exact version with pip and uv (bounded retries only when the installer reports that the verified exact pin is unavailable), then creates the GitHub release with its changelog, notes, distributions and checksums. It never triggers on release tags or pushes a release commit.

- Before reservation, correct a failed check through a reviewed PR. If main advanced, let the newer run evaluate all changes since the last release.
- After reservation, **rerun all jobs at the same SHA** to reconcile a partial upload. Existing PyPI files must match, including their filenames and hashes. Only absent files are sent. A complete matching upload proceeds directly to verification. An incomplete previous GitHub release blocks the next reservation.
- A hash conflict, unexpected file, yank, changed tag or mismatched rebuild requires investigation. Never force a tag, overwrite a file, or skip an index error. If an interrupted GitHub upload left a draft, check the draft and its assets before resuming. A public package may exist even if post-upload verification failed.

## Historical provenance

The original `v1.0.0` tag predates packaging and viewer corrections. The [archival source](https://github.com/saraeloop/noesis/tree/noesis-core-v1.0.0) for [PyPI 1.0.0](https://pypi.org/project/noesis-core/1.0.0/) is `8d604e57bbc9335f49c62b39b8b481969b70cadf`. The [historical workflow run](https://github.com/saraeloop/noesis/actions/runs/50515911261) used the following SHA-256 hashes.

```text
762f0b433d4afa4bc3229a509256f8291f5f5bfe7a7fbc93a27fb0104225409e  noesis_core-1.0.0-py3-none-any.whl
7a245ac79faaf126ea9e40fc66b45bbe610dff3961696d8b0e04f1719112090c  noesis_core-1.0.0.tar.gz
```

Consumers needing reproducibility should pin a published version and commit their own lockfile. Package qualification makes no claim about cognitive performance.
