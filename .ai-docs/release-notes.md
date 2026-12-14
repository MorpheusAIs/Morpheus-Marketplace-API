# Release Notes Process — Morpheus-Marketplace-API

This document describes how the curated release notes body is authored, merged, and published as a GitHub Release. It applies to pre-releases (pushed to `test`) and production releases (pushed to `main`). Nothing is released from `dev`.

## Who writes the curated body and where

The curated body is the pull request description written by the maintainer who opens a **promote** PR into `test` or a **Release** PR into `main`.

- Feature/fix/docs PRs target `dev`.
- A maintainer opens a promote PR (`dev` → `test`) with a title starting with `promote:`.
- A maintainer opens a Release PR (`test` → `main`) with a title formatted as `Release vX.Y.Z — <themes>`.

## Merge setting that must stay

The repository’s merge-commit settings must remain:
- `merge_commit_title=PR_TITLE`
- `merge_commit_message=PR_BODY`

These settings ensure that when a promote or Release PR is merged with a merge commit, the curated PR body becomes the body of the merge commit. Squash and rebase merges, or changing these settings, would put something other than the curated body into the release.

## How the body reaches the release

1. A maintainer merges a promote or Release PR using a **merge commit** (with the settings above). The merge commit message becomes `PR_TITLE`, a blank line, then `PR_BODY`.
2. The Create-Release job in `.github/workflows/build.yml` triggers after a successful deploy on push to `test` (pre-release) or `main` (release). It does not run on pushes to `dev`.
3. The job writes `$RUNNER_TEMP/release-notes.md` containing the heading `## 📝 Release Notes` followed by `git log -1 --pretty=format:%B` of the pushed commit (the merge commit).
4. The job runs:
   ```
   gh release create "$TAG" --target "$GITHUB_SHA" --notes-file "$RUNNER_TEMP/release-notes.md"
   ```
   It adds `--prerelease` unless the ref is `main`.
5. Tag naming: `vX.Y.Z` on `main`; `vX.Y.N-test` on `test` where N is the number of non-merge commits since the merge-base with `main`.

## Checklist for the promote / Release PR author

- [ ] Write the release notes as the PR description (curated body) in the promote or Release PR.
- [ ] Do **not** use a squash or rebase merge — the PR must be merged with a **merge commit**.
- [ ] Confirm the PR title follows the required format:
  - `promote: ...` for promote PRs into `test`.
  - `Release vX.Y.Z — <themes>` for Release PRs into `main`.
- [ ] In the merge dialog, leave the title and body unedited (they default to PR_TITLE and PR_BODY).
- [ ] After the workflow runs, confirm the release body contains the expected curated content.
