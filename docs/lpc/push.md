# lpc push

Push a folder to GitHub with your own GitHub login. lpc creates the repo when it is missing.

## Synopsis

```sh
lpc push [DIR] [--name NAME] [--org ORG] [--private | --public] [-m MESSAGE]
```

The global flags (`--json`, `--yes`, `--no-input`, `--no-open`) work here too, in any position. See
[Agents and scripts](#agents-and-scripts).

What lpc does, in order:

1. `git init` (branch `main`) when the folder is not a git repo yet.
2. Writes a `.gitignore` when there is none, or adds the lines that keep secrets out (`.env`, `.env.*`, `.dev.vars`, key
   files, `.npmrc`, `.netrc`, `.git-credentials`).
3. Checks for secrets. Untracked `.env` and key files are added to `.gitignore`. When a secret file is already tracked, or
   was in an earlier commit, or a file holds something that looks like a secret, nothing is pushed (exit code 13,
   `forbidden`).
4. Commits what changed (`first commit`, or `update from lpc push`, or your `-m`).
5. When there is no `origin`: creates the GitHub repo `<you>/<folder name>` (or `--org`, `--name`) if it does not exist, and
   sets it as `origin`.
6. Pushes the current branch and sets the upstream.

Steps 1, 2 and 4 happen on this computer, so after a failed push (no GitHub connection, no internet) the folder may already
be a git repo with a `.gitignore` and a commit. Run `lpc push` again once the problem is fixed.

### Private by default

A new repo is **private** unless you ask for public. In a terminal lpc asks once (`private/public`, Enter means private).
With `--yes`, `--json`, `--no-input`, or no terminal (an agent, a script), it does not ask and the repo is private; it never
stops with exit 5 for this question. The choice is kept in `.logicpacks/lpc.json` for the folder. An existing repo is never
changed.

### What it needs

- git on the PATH (exit code 9 when it is missing).
- A GitHub connection: `lpc connect github`, or your `gh` login (lpc reads it when there is no connection). See
  [lpc connect](connect.md). `LPC_GITHUB_TOKEN` in the environment also works. Without any of these lpc stops with exit
  code 9 (`missing_dependency`) before it talks to GitHub.
- The token reaches git through a credential helper that reads an environment variable. It is never in the command line,
  the remote URL or `.git/config`.

When the repo has no git name and email set, lpc sets them from your GitHub account (the GitHub noreply email).

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder to push (default: the current folder) | built |
| `--name NAME` | the repo name for a new repo (default: the folder name) | built |
| `--org ORG` | create the repo in this organization instead of your account | built |
| `--private` | a new repo is private (the default) | built |
| `--public` | a new repo is public | built |
| `-m MESSAGE` | the commit message (also `--message`) | built |
| `--json` | global: one JSON object on stdout; progress goes to stderr | built |
| `--yes` | global: no questions; a new repo is private unless `--public` | built |
| `--no-input` | global: never prompt; a new repo is private unless `--public` | built |
| `--pr` | open a pull request instead of pushing to the branch | planned |

## Examples

### Mac and Linux

```sh
lpc connect github
lpc push
lpc push ~/projects/my-app --name my-app --public -m "first version"
lpc push --yes --json
```

### Windows (PowerShell)

```powershell
lpc connect github
lpc push
lpc push $HOME\projects\my-app --name my-app --public -m "first version"
lpc push --yes --json
```

## JSON output

With `--json`, stdout is exactly one JSON object on one line:

```json
{"ok": true, "repo": "you/my-app", "remote": "https://github.com/you/my-app.git", "branch": "main", "commit": "<sha>",
 "created": true, "fresh_git": true, "url": "https://github.com/you/my-app", "private": true,
 "command": "push", "exit_code": 0}
```

`private` is there only when lpc created the repo. An error has the same shape for every lpc command:

```json
{"ok": false, "error": {"code": "forbidden", "message": "not pushed: secret files are in this git repo: ...",
 "hint": "keep secrets in .env (never uploaded or pushed)"}, "exit_code": 13, "command": "push"}
```

`error.code` is the name from the exit code table below; `hint` is there only when lpc has one.

## Agents and scripts

- Add `--json` to get one JSON object on stdout; git and progress output go to stderr.
- Pass `--private` or `--public` so the visibility is your choice, not the default. Without a terminal lpc never asks: a new
  repo is private, so push never stops with exit 5 (`needs_confirm`).
- A secret refusal (exit 13) means nothing left this computer. Tell the person which files, do not work around it.
- `lpc agent-help` (or `lpc agent-help --json`) lists every command, flag, exit code and JSON field; the same reference ships
  as `llms.txt` (in the package at `lp/lpc/llms.txt`).

## Exit codes

| code | name | meaning |
|---|---|---|
| 0 | ok | pushed |
| 1 | error | anything else: a git command failed (the push itself included), GitHub answered in a way lpc did not expect |
| 2 | usage | unknown option, `--private` with `--public`, nothing to push (no files git would keep) |
| 6 | not_found | GitHub says the repo or organization does not exist (or your token cannot see it) |
| 8 | conflict | GitHub refused the new repo (for example the name is taken) |
| 9 | missing_dependency | git is not installed, or GitHub is not connected (`lpc connect github`) |
| 12 | network | the GitHub API could not be reached |
| 13 | forbidden | refused, nothing pushed: secret files in the repo or its history, a secret in a file, or GitHub refused the token |
| 130 | interrupted | stopped with Ctrl+C |

## Offline

`lpc push` talks only to GitHub. It never needs the LogicPacks API. Without internet a GitHub API call (making the repo)
fails with exit code 12 (`network`), and `git push` itself fails with exit code 1 and git's message. The commit may already be
made locally; run `lpc push` again later.

## Related

- [lpc connect](connect.md): connect GitHub first
- [lpc deploy](deploy.md): put the same folder live on Cloudflare
- [lpc command docs](README.md)
