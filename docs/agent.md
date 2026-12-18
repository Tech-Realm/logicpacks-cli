# lp agent

A light AI agent in your terminal. It reads and edits files, runs commands, searches the web and uses the LogicPacks CLI
for you (packs, machines, GPUs, deploys). It runs on your LogicPacks AI tokens: no provider key to paste.

```
lp agent                       # a session in this folder
lp agent -p "fix the failing test"            # one task, prints the answer (add --auto to let it run commands)
lp agent --continue            # go on with the last session of this folder
lp agent --resume <id>         # a saved session (lp agent --list, --list --all)
lp agent --model deepseek-v4-pro              # the bigger model (lp ai models lists them)
```

Running `lp` with nothing after it in a terminal offers to start the agent.

## In a session

| | |
|---|---|
| `/help` | the commands |
| `/clear` | a new session (the old one stays saved) |
| `/compact` | summarise the conversation to free room (also happens by itself when it gets long) |
| `/cost` | tokens used in this session and tokens left |
| `/model [id \| list]` | show or switch the model |
| `/resume [id]`, `/sessions` | saved sessions |
| `/auto` | approve every step without asking (again to turn off) |
| `/todo` | the agent's todo list |
| `/exit` | quit (Ctrl-D too) |

Ctrl-C stops the current answer or command; Ctrl-C twice at the prompt quits. End a line with `\` to type more lines.

## Tools and approvals

Shell (with a timeout), read / write / edit files (exact replace), find files, search in files, list folders, fetch a web
page, open a link, a todo list, and `lp` itself. Reading and searching run at once, and so do read-only `lp` commands
(`pack find`, `pack use`, `machine ls`, `gpu prices`, `--help` ...). Everything else asks first: **y** yes, **n** no,
**a** always for that tool in this session. `--auto` (or `/auto`) approves all. With `-p` and no `--auto`, steps that
would change something are refused and the agent says what it wanted to run.

The agent follows `AGENTS.md`, `LOGICPACKS.md` or `CLAUDE.md` in the folder (and its parents up to the repo root).
It looks for a ready pack (`lp pack find`) before building something itself, asks before anything that spends credits,
and shows proof when it says it is done.

In a LogicPacks workspace it also knows the browser terminal: links open with an Open button, `download <file>` sends a
file to your device, `lpm-serve` gives a web app a link, and `lpm-callback` finishes a sign-in that calls back to localhost.

## Key and tokens

The key comes from `LOGICPACKS_API_KEY`, else the LogicPacks workspace you are in, else your signed-in account
(`logicpacks deploy login` or `logicpacks login`). It is never printed. After each answer you see the tokens used and the
tokens left. When there are no tokens (none yet, or used up) the agent says when usage resets, if it does, where to
apply for an AI grant (https://logicpacks.io/access), and that subscriptions are coming soon.

Sessions are saved after every step in `~/.logicpacks/agent/sessions/`.
