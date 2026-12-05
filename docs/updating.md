# Updating

- `lp self-update` downloads the release named in `https://downloads.logicpacks.io/lp/latest.json`, checks its SHA-256 and
  replaces the installed `lp.pyz` (`--check` only reports). lp checks for a newer release at most once a day and prints one line
  when there is one (`LP_NO_UPDATE_CHECK=1` turns that off).
- Packs shared with you: `lp space sync --all`. Your own packs: `lp push` again.
- Generated docs inside spaces: `lp docs build` (only between `<!-- lp:generated:start -->` and `<!-- lp:generated:end -->`).
- Versions: `lp pack bump <pack> patch|minor|major -m "..."` writes CHANGELOG.md and re-runs checks; `lp pack diff <space>/<pack>@a..b`.
