# Releasing a new version (maintainers)

Users install and update **only published releases**: the installer (`scripts/remote-bootstrap.ps1`)
checks out the newest `v*` tag, and the bot tells its owner once a day when a newer GitHub release
exists. Pushing to `main` alone reaches nobody except people who deliberately run `-Version main`.

## Checklist

1. **Tests pass**: `python -m pytest` locally, and the GitHub Actions run on `main` is green.
2. **Bump the version** in both places (a test checks that they match):
   - `pyproject.toml` → `version = "X.Y.Z"`
   - `secretary/__init__.py` → `__version__ = "X.Y.Z"`
3. **Changelog**: rename `## [Unreleased]` in [CHANGELOG.md](../CHANGELOG.md) to
   `## [X.Y.Z] - YYYY-MM-DD` and add a fresh empty `## [Unreleased]` above it.
   - If users must change anything (a renamed or removed `config.toml` key, a new required setting,
     a data or KB format change, a new step for Hermes), add a section **`### Action needed`** at the
     top of the version's entry, saying exactly what to change. The bot looks for these words: the
     owner's update notice then warns "read the release notes before updating".
   - Renamed or removed config keys make the installer refuse the update and roll back until the
     user has changed `config.toml`, so the Action needed text must tell them how.
4. **Commit and tag**:

   ```powershell
   git commit -am "Release vX.Y.Z"
   git tag vX.Y.Z
   git push origin main --tags
   ```

5. **Publish the GitHub release** with the changelog section as notes and the two installer scripts
   attached. The install guide downloads `remote-bootstrap.ps1` from the latest release:

   ```powershell
   gh release create vX.Y.Z --title "vX.Y.Z" --notes-file notes.md scripts/remote-bootstrap.ps1 scripts/install-task.ps1
   ```

   (`notes.md` = the version's section of CHANGELOG.md.) Don't mark normal releases as
   pre-release: the bot ignores pre-releases, and `latest` skips them.
6. **Check**: <https://github.com/artiomenko/tg-secretary/releases/latest/download/remote-bootstrap.ps1>
   downloads the new script, and an installed bot shows "Update available" in `/status` within a day.

## Versions

`MAJOR.MINOR.PATCH`: PATCH for fixes, MINOR for new features (with or without Action needed),
MAJOR for big changes in how the secretary is set up or how its data is stored.

## Testing an upcoming release

Testers can follow `main` with
`powershell -NoProfile -ExecutionPolicy Bypass -File C:\secretary\app\scripts\remote-bootstrap.ps1 -Version main`
and go back with `-Version latest`.
