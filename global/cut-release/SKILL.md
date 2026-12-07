---
name: cut-release
description: Cut, tag, publish, and verify a release on GitHub (brpjerry/workflows tag/dispatch releases, prereleases, Arch-only -N rebuilds, and draft-only releases) or Forgejo (n5pro-packages/arch-ci vcs, upstream-vcs, release, and overlay packages). Covers preflight detection, version bumps and release notes via PR, prior-CI gating, tagging, watching CI/publish runs, and verifying published assets. Use when cutting, bumping, tagging, rebuilding, or verifying a release on GitHub or Forgejo.
---

# cut-release

Cut and verify a release cleanly on either **GitHub** (`brpjerry/workflows`) or **Forgejo** (`n5pro-packages/arch-ci`). Always respect local `AGENTS.md` / `CLAUDE.md` overrides, and use `pr-review-loop` for any PR opened along the way.

## 0. Preflight and forge detection

1. Fetch first (`git fetch --all --prune` — a maintainer service may have pushed commits or tags) and require a clean working tree. Check `git remote get-url origin` and the default branch (`main`, `master`, or `fork-master`).
2. Identify the release pipeline:
   - **GitHub (`brpjerry/workflows`):** `.github/workflows/release.yml` calls `brpjerry/workflows/.github/workflows/release-preflight.yml` and `release-publish.yml`. Follow **Section 1**.
   - **Forgejo (`n5pro-packages/arch-ci`):** `.forgejo/workflows/arch-package.yaml` + `packaging/arch/package.toml`. Follow **Section 2**.
   - **Other release workflow** (e.g. Android APK or custom workflow): read `.github/workflows/release*.yml` or `.forgejo/workflows/*.yaml` directly, follow its version/tag/signing contract, and still apply the PR, verification, and reporting rules below.
3. Ask the owner before making changes if the target release kind (major, minor, patch, prerelease, or Arch-only rebuild) or version number is ambiguous.

---

## 1. GitHub releases (`brpjerry/workflows`)

### 1.1 Read the repo's release contract
Inspect `.github/workflows/release.yml` before editing anything:
- Version files: `manifest-path`, `manifest-format`, `pkgbuild-path`, `extra-version-files`
- Notes: `notes-dir` (default `release-notes`), `require-notes`
- Policy flags: `allow-pkgrel-override`, `reject-arch-only`, `draft-only`, `ci-workflow` (default `.github/workflows/ci.yml`), `require-ci-passed` (default `'auto'`)

### 1.2 Tag forms and CI behavior
| Release kind | Tag format | `pkgver` / `pkgrel` | Release CI (`skip-ci`) | `mark-latest` |
| --- | --- | --- | --- | --- |
| Major (`X >= 1`) | `vX.0.0` | `X.0.0` / `1` | Full CI + `makepkg check()` (`false`) | `true` |
| Minor / patch (incl. `v0.Y.Z`, `vX.Y.Z.W`) | `vX.Y.Z` | `X.Y.Z` / `1` | Skips non-packaging CI & `makepkg check()`, still runs `arch-check` (`true`) | `true` |
| Arch-only rebuild (`N >= 2`) | `vX.Y.Z-N` | `X.Y.Z` / `N` | Same as minor/patch (`true`); rejected if `reject-arch-only: true` | `false` |
| Prerelease | `vX.Y.Z-(alpha\|beta\|rc)[.N\|N]` | `X.Y.Z<pre>` / `1` | Full CI + `makepkg check()` (`false`) | `false` (GitHub) |

### 1.3 Review changes and prepare the version-bump PR
Review `git log <prev-tag>..origin/<default> --oneline` to confirm the bump and draft accurate, concise release notes.

When files must change (new version, required release notes, or packaging fixes):
1. Branch `release/<tag>` off `origin/<default>` (never push directly to `<default>` on GitHub).
2. Update every version file declared in `release.yml` (`manifest-path`, non-templated `pkgbuild-path`, and all `extra-version-files`), plus lockfiles (`Cargo.lock`, `package-lock.json`, etc.) when CI uses `--locked` / `npm ci`.
   - For Arch-only rebuild tags `vX.Y.Z-N`: if `allow-pkgrel-override: true`, leave static `PKGBUILD` at `pkgrel=1` (`arch-build` stamps `pkgrel=N`); if `allow-pkgrel-override: false` (and `reject-arch-only` is not `true`), bump `pkgrel=N` in `PKGBUILD` in the PR.
3. Write `<notes-dir>/<tag>.md` when `require-notes: true` or the repo already keeps files in `<notes-dir>/`.
4. Validate locally before pushing:
   - If a local checkout of `brpjerry/workflows` is available (e.g. `../workflows`), run `python3 ../workflows/scripts/preflight.py --check-sync ...` (and `--tag <tag> --allow-pkgrel-override true` as applicable).
   - Run the repo's fast unit/lint checks and `shellcheck packaging/arch/*.sh` if packaging changed.
5. Push, open a PR targeting `<default>`, run `pr-review-loop` (wait for `.github/workflows/ci.yml` + autoreview + feedback), squash-merge when authorized, and fast-forward local `<default>` to `origin/<default>`.

### 1.4 Verify the prior-CI gate before tagging
Whenever `skip-ci=true`, `release-preflight.yml` (`require-ci-passed: 'auto'`) verifies:
1. Direct `ci-workflow` run on `<commit>` (excluding `workflow_call`): passes if latest completed run is `success`, fails immediately if completed non-success.
2. If direct CI is pending/absent (e.g., tagging right after merging a PR): finds the merged PR with `merge_commit_sha == <commit>` and requires its PR head `ci-workflow` `completed` + `success` AND every other PR workflow on that PR head completed with `success`/`skipped`/`neutral`.

If the target commit was not produced by a green PR merge, wait for its default-branch `ci.yml` run to succeed before pushing the tag (or plan to dispatch with `-f run-ci=true`).

### 1.5 Tag, watch, and verify
1. Identify the exact target `<commit>`:
   - After a release PR merged: its squash-merge commit (`gh pr view <n> -R OWNER/REPO --json mergeCommit -q .mergeCommit.oid`), NOT whatever `origin/<default>` happens to point to later (in case a maintainer service pushed in between).
   - If no PR was needed (e.g. a no-diff Arch rebuild): the exact commit reviewed in 1.3.
2. Create and push an annotated tag on `<commit>`:
   ```sh
   git tag -a <tag> <commit> -m "<tag>"
   git push origin <tag>
   ```
   To re-run a release or force full CI + `makepkg check()` on a minor/patch/rebuild tag:
   ```sh
   gh workflow run release.yml -R OWNER/REPO --ref <tag> -f tag=<tag> [-f run-ci=true]
   ```
3. Watch `release.yml` for this exact tag to completion: list with `gh run list -R OWNER/REPO --workflow release.yml --branch <tag> --limit 5 --json databaseId,headSha,status,conclusion` (re-listing until the run for `<tag>` / `<commit>` appears), then run `gh run watch <run-id> -R OWNER/REPO --exit-status`. Never use `gh event listen`.
4. Verify the release metadata and latest flag:
   - Run `gh release view <tag> -R OWNER/REPO --json url,tagName,isDraft,isPrerelease,assets` and confirm `isDraft` matches `draft-only` (`true` only when `draft-only: true`), `isPrerelease` matches the tag, all expected artifacts plus unified `SHA256SUMS` are present, and no stray `*-debug-*.pkg.tar.zst` was uploaded.
   - Check `gh release list -R OWNER/REPO --limit 10 --json tagName,isLatest` (`isLatest` is available on `list`, not `view`) and confirm `isLatest` is `false` for Arch-only rebuilds and prereleases.
   - If `draft-only: true`, link the verified draft URL and tell the owner it is ready for manual publication.

---

## 2. Forgejo releases (`n5pro-packages/arch-ci`)

### 2.1 Read the repo's package contract
Inspect `packaging/arch/package.toml` and `.forgejo/workflows/arch-package.yaml`:
- Default branch (`main`, `master`, or `fork-master`)
- `version.mode` (`vcs`, `upstream-vcs`, `release`, or `overlay`) and optional `version.paths`
- `build.pr_build` (`false` on heavy overlays) and `build_runner` (`n5pro-arch` vs `desktop-arch`)

### 2.2 Prepare the release change by `version.mode`
- **`vcs`:** Continuous delivery — every squash-merge to the default branch (touching `version.paths` if configured) builds and publishes `r<count>.g<sha12>-1`. Because `publish.py` refuses overwriting an existing version, forcing a rebuild requires a new touching commit.
- **`upstream-vcs`:** Bump the base version in `version.manifest` (`Cargo.toml`, `pyproject.toml`, or `VERSION`) when cutting a new base version; merging publishes `<base>.r<count>.g<sha12>-1`.
- **`release`:** Update static `pkgver` / `pkgrel`, pinned upstream source URL, and verified `sha256sums` in `packaging/arch/PKGBUILD` (never an unpinned branch).
- **`overlay`:** Update `packaging/arch/upstream.env`, sync `upstream/`, and refresh `patches/`; confirm `overlay.py version` resolves cleanly. Check with the owner before triggering a heavy `desktop-arch` rebuild (e.g. `qt6-webengine`) if it will tie up the desktop.

### 2.3 Validate locally before opening the PR
```sh
n5pro-arch-config validate
shellcheck packaging/arch/*.sh
n5pro-arch-build --version
n5pro-arch-build --snapshot-only
```
(If `n5pro-arch-tools-git` is not installed locally, run the equivalent scripts from a local `n5pro-packages/arch-ci/tools/` checkout. Run a full local `n5pro-arch-build` when packaging recipes changed and Podman is available.)

### 2.4 PR → CI → Squash-merge → Verify publish
Derive `<host>` from the Forgejo remote URL (e.g. `forge.internal`).

1. Branch off `origin/<default>`, commit, push, and open a PR (`fj pr create -H <host> -r OWNER/REPO --base <default> --head <branch> "<title>" --body-file <file>`). Run `pr-review-loop` if the repo is autoreviewed.
2. Verify PR CI succeeds via `fj actions tasks -H <host> -r OWNER/REPO` (avoid `fj pr status`).
3. **Squash-merge:**
   - If the repo is autoreviewed, merge through `pr-review-loop` (`prloop.py merge <id> --method squash`) so the reviewed-head gate, feedback check, and stacked-PR retargeting are enforced.
   - Only on Forgejo repos without an automatic reviewer, merge directly with `fj pr merge -H <host> OWNER/REPO#<id> --method squash --delete` (or `fj pr merge <id> --method squash --delete` inside the checkout).
   - Always squash-merge so first-parent `vcs` commit counts stay strictly monotonic.
4. Watch the post-merge default-branch `push` workflow (`plan` → `build` → `publish`) through `success` via `fj actions tasks -H <host> -r OWNER/REPO`.
5. `arch-ci` automatically verifies every upload anonymously with `gpgv` and SHA-256. If an upload or verification is ever interrupted, never delete or overwrite registry entries — verify or resume from the retained `.pkg.tar.zst` under `${XDG_STATE_HOME:-~/.local/state}/n5pro-arch-builds/` using `n5pro-arch-publish --verify-only <pkg>`.
6. Switch back to `<default>`, fast-forward it, and remove the merged local branch:
   ```sh
   git checkout <default>
   git pull --ff-only origin <default>
   git branch -D <branch>
   ```

---

## 3. Rules and reporting

- Never push directly to `<default>` on GitHub. Never delete, re-tag, or force-push a pushed release tag: if a release workflow fails on a transient error before publishing, re-dispatch `release.yml` for that tag; if a code or packaging fix is needed, land the fix via PR and cut the next patch or `-N` rebuild tag.
- Never claim CI, tagging, or publication succeeded without observing the completed workflow run and published release/artifact.
- End every release with a concise summary: forge and repository, tag or resolved Arch package version, commit SHA, release URL or Forgejo Actions run number, published assets/packages, whether CI ran in full or via the prior-CI gate, and any remaining manual step (such as publishing a `draft-only` draft).
