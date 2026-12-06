# Super Skills, opening a repo, and sharing yours

Skills, tools and compute for AI agents. This doc covers Super Skills, opening a repo, and sharing yours: "works on my
machine" becomes "works on theirs". Everything here runs on the person's own machine; LogicPacks hosts nothing for it.

## Open someone's repo (no account)

Change `github.com` to `logicpacks.io` in a repo link and give it to your agent, or run it yourself:

```sh
logicpacks open https://logicpacks.io/acme/demo-shop      # also: acme/demo-shop, github.com URLs, git@ URLs
```

1. The first run of someone else's repo asks **you** (a dialog, or the terminal); an agent cannot say yes for you.
2. It clones the repo (or uses the pack the registry knows for it: `GET /v1/repos/<owner>/<repo>`).
3. For each key the project needs: a key already in your vault is used; at a terminal you may paste one (it goes into
   your vault, hidden while you type); otherwise the service runs as a **local stateful mock** with a mock key
   (see [mocks.md](mocks.md)).
4. Setup runs once, the app starts, and lp waits until it is healthy. Your git tree stays clean: everything lp writes is
   in `.logicpacks/` (state, `.env.lp`) or excluded through `.git/info/exclude`.
5. It lists the project's Super Skills and links them where agents look (`.claude/skills/`, `.agents/skills/`).

`logicpacks up [path] [--keys mock|real]`, `logicpacks down [path]`. Options: `--keys ask|mock|real`,
`--wire auto|keyd|env|branch` (how calls reach the mock: base-URL env vars, keyd's TLS routing of the real hostnames, or
a local branch `lp/mocks` with host rewrites, removed by `logicpacks mock unwire`), `--no-start`, `--json`.

No handle, no registry account and no LogicPacks key are created on this path.

## Super Skills

A Super Skill is a project skill an agent can trust: `SKILL.md` in the Agent Skills format (Claude Code, Codex, OpenCode
and others load it as is), plus `refs.yaml` that pins every code reference by hash (Pack Protocol 1.1 draft, Appendix B).

```
.logicpacks/skills/change-order-status/
  SKILL.md     where the code is (path:line + symbol), how to try it with demo data, do / don't, verify commands
  refs.yaml    code[] {id, path, symbol, lines, sha256, role}, screens, flows (demo seed/url/action/expect), services, chats, verify
```

| command | what it does |
|---|---|
| `logicpacks skills scan [--json]` | frameworks, routes, screens, handlers, services and key NAMES, demo seeds, and candidate flows with path:line |
| `logicpacks skills gen <name> --flow <flow>` | writes a first skill from the scan (no model involved), then prints a brief to improve it with your agent |
| `logicpacks skills brief --flow <flow> --skill <name>` | the brief an agent follows to write or improve the skill (ends with "validate exits 0") |
| `logicpacks skills validate [name]` | frontmatter, refs ok / moved / stale / missing, seeds present, no secrets or .env values, no prompt injection |
| `logicpacks skills refresh [name]` | moved code: rewrites `lines` and the path:line citations in SKILL.md. Stale code is reported, never re-pinned silently |
| `logicpacks skills sync [--project]` | links skills into `.claude/skills` + `.agents/skills` (git-excluded); `--project` also writes the AGENTS.md block |
| `logicpacks skills ls / show <name>` | list, or print one with live ref status |
| `logicpacks skills chats add <name> --file chat.txt` | adds a redacted excerpt (<= 2 KB) of the conversation that shaped the code |
| `logicpacks skills import-legacy` | converts old `.logicpacks/packs/*.json` recipes |

The SKILL.md body works without lp: it names the project's own seed/start commands next to `logicpacks up`.
Over MCP (`lp mcp`): `list_super_skills`, `get_super_skill`, `generate_super_skill` (validate-only or write), `open_repo`,
`mock_state`, `share_my_repo`. (`lp skill` and the MCP tools `list_skills` / `propose_skill` are your **personal** skills,
a different thing.)

Hashes: the region's lines with trailing whitespace removed and blank lines dropped, joined by `\n`, SHA-256. Moving code
is not stale; changing it is.

## Share your own repo (no account)

After a repo runs, lp shows once per machine:

> Works on your machine now. Share your own repo the same way: logicpacks share-repo (no account).

```sh
logicpacks share-repo [path] [--json]
```

For a public GitHub repo it returns the link (`https://logicpacks.io/<owner>/<repo>`), a prompt to paste to any agent,
a README badge, and asks the converter for a draft anonymously (`POST {LP_CONVERTER or https://convert.logicpacks.io}/api/drafts`;
the draft's owner token is kept in `~/.logicpacks/drafts.json`, mode 600). It counts one reshare with only a 16-hex hash of
the repo name (`POST /v1/reshare`). Private repos and folders without a GitHub remote get an explanation and nothing is sent.
Over MCP, `share_my_repo` first returns `needs_approval` with what it will do; the agent must ask you, then call it with
`confirm: true`.

## Public packs without an account

- `pack use <space>/<pack>` counts one use per day per address (`GET /v1/spaces/<id>?pack=` records it), so public
  usage numbers include people who never signed up.
- Public packs that live only in git get bundles from `scripts/mirror_public_bundles.py` (systemd `deploy/lp-mirror.*`),
  so `get_pack` works for them.
- The remote MCP server answers `search_packs`, `get_pack` and `open_repo` without sign-in when `LP_MCP_ANON_READ=1`;
  everything else returns 401 with `WWW-Authenticate` (sign in).

## Tests

`python3 -m unittest tests.test_superskills tests.test_mock_stripe_state tests.test_open_noaccount`, and the acceptance
script `python3 tests/acceptance/skills.py` (`--browser` on the VPS via `sh tests/acceptance/skills_vps.sh`, `--agents` for
the Claude Code / Codex check, `--landing` for the site).
