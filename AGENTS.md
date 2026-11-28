# Agent notes

## PR titles

PRs are squash merged and the PR title becomes the commit message, so the title has to follow [Conventional Commits](https://www.conventionalcommits.org) (e.g: `feat: ...`, `fix: ...`, `ci: ...`, `chore(deps): ...`).

release-please reads those titles to write the changelog and pick the next version:

- `feat` and `fix` show up in the changelog and bump the patch version.
- A breaking change (`feat!: ...` or a `BREAKING CHANGE:` footer) bumps the minor version.
- Other types such as `ci`, `chore`, `docs`, `refactor` and `test` are left out of the changelog and don't trigger a release.

## Releases

release-please cuts the releases (see `.github/workflows/release-please.yml` and `release-please-config.json`). It keeps a release PR open against `master`, and merging that PR creates the tag and the GitHub release.

- Don't edit `CHANGELOG.md`, `.release-please-manifest.json` or the `[workspace.package]` version in `Cargo.toml` by hand. The release PR updates them.
- Don't create tags or GitHub releases manually. Releases are immutable, so a published tag can't be moved. If a release is bad, fix it with a new patch release.
- To release a specific version (e.g: to match a new ere-guests version), add a `Release-As: x.y.z` line to the commit body.
- A new workspace crate should use `version.workspace = true` and needs its own `Cargo.lock` entry in `release-please-config.json`, next to the existing ones. Without it the release PR leaves `Cargo.lock` out of date and `--locked` builds fail.
