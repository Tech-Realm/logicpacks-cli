# Windows `lpc stop --all` under wine (January 2027)

Bug (wine smoke, lpc/wf-wine-smoke finding 1): after `lpc creative .`, `lpc stop --all` left m70.exe running. On
release/lpc-1.1.0 0ff742a5 it also left the hub (lpws.exe hub: lpc looked for hub.json under HOME while lpws writes it
under LP_HOME when that is set), a Creative Studio the hub started, and the Spaces page server (python.exe).

Fix (lp/lpc/servers.py, registry.py, cmd_stop.py, cmd_hub.py, paths.py): `lpc stop` finds every kind where its state
really lives (registry: code, mail; LP_HOME/creative/<id>/server.json; <hub dir>/ws/*/<kind>/server.json for the hub's
creative/jupyter children; LP_HOME/ws/<h>/server.json for lpws servers the hub started; LP_HOME/run/spaces-api.json;
<hub dir>/hub.json), stops the hub's children before the hub, and on Windows ends each server's process tree with
`taskkill /T /F` (TerminateProcess only as a fallback). A state file whose pid is alive but whose port no longer answers
(pid reused) is left alone. POSIX keeps SIGTERM then SIGKILL (the hub's children: their process group).

How to rerun: `tests/win/wine_stop_all.sh <dist dir>` (or `LPC_WINE_STOP_DIST=<dist dir> python3 -m unittest
tests.test_wine_stop_all_files`). Needs wine; about a minute once the prefix exists.

## Before the fix (release/lpc-1.1.0 0ff742a5, same harness, same binaries)
12 pass, 6 fail: `stop --all` stopped only kinds ['code', 'mail']; left in tasklist: m70.exe (lpc creative), m70.exe
(the hub's child), lpws.exe (the hub), python.exe (Spaces).

## After the fix
18 pass, 0 fail in 13 s. binaries: 0.1.0-pub (2f9219bf695d...), wine-11.0, Windows Python 3.12.8, host Darwin arm64

| check | result | ms | detail |
|---|---|---:|---|
| no lpc servers before the run | pass |  | none |
| lpc code proj (lpws.exe) | pass | 1537 | rc=0 {"ok": true, "kind": "code", "folder": "Z:<lp>\\.cache\\wf-win-stop-creative\\run\\work\\proj", "url": "http://127.0.0.1:618  |
| lpc creative proj (m70.exe) | pass | 2544 | rc=0 {"ok": true, "url": "http://127.0.0.1:61979/", "pair": "http://127.0.0.1:61979/pair?c=<redacted>", "pid": 304, "port": 61979, "reused": fa  |
| lpc mail (lpmail.exe) | pass | 756 | rc=0 {"ok": true, "kind": "mail", "folder": "Z:<lp>\\.cache\\wf-win-stop-creative\\run\\work\\lphome\\mail", "url": "http://127.0  |
| lpc spaces open (Spaces page, python.exe) | pass | 1362 | rc=0 pid 372  |
| lpc proj2 (the hub, lpws.exe hub) | pass | 601 | rc=0 {"ok": true, "kind": "hub", "folder": "Z:<lp>\\.cache\\wf-win-stop-creative\\run\\work\\proj2", "url": "http://127.0.0.1:747  |
| the hub starts Creative Studio for proj2 (m70.exe, its child) | pass |  | pid 440 port 62049 |
| all of them run (tasklist) | pass |  | started {'code': 232, 'creative': 304, 'mail': 328, 'spaces': 372, 'hub': 396, 'hub-creative': 440}; tasklist servers {232: 'lpws.exe', 304: 'm70.exe', 328: 'lpmail.exe', 372: 'python.exe', 396: 'lpws.exe', 432: 'python. |
| lpc --json stop --all | pass | 3217 | rc=0 kinds ['code', 'creative', 'hub', 'mail', 'spaces'] pids [232, 304, 328, 372, 396, 440]  |
| stop --all names every kind (code, creative, mail, spaces, hub) | pass |  | stopped kinds ['code', 'creative', 'hub', 'mail', 'spaces'] |
| no lpws.exe / m70.exe / lpmail.exe / python.exe left (tasklist) | pass |  | none |
| code (pid 232) gone | pass |  |  |
| creative (pid 304) gone | pass |  |  |
| mail (pid 328) gone | pass |  |  |
| spaces (pid 372) gone | pass |  |  |
| hub (pid 396) gone | pass |  |  |
| hub-creative (pid 440) gone | pass |  |  |
| a second stop --all has nothing to stop | pass | 914 | rc=0 {"ok": true, "stopped": [], "command": "stop", "exit_code": 0} |

## Review fix pass (2 Jan 2027)
- Hub dir: only the one lpws uses (LP_HOME/hub when LP_HOME is set, else $HOME/.logicpacks/hub). `LP_HOME=<x> lpc stop
  --all` no longer stops the HOME profile's hub or the children it started.
- A server this lpc runs inside (an agent in a hub or lpws terminal) is left running and listed in `skipped` with a
  reason; lpc finishes with its JSON and exit 0 instead of dying in its own taskkill /T.
- The hub's code children (if one has a server.json under <hub dir>/ws) get lpws's clean stop first, like the others.
- Windows `--kind hub`: the server.json files of children that ended with the hub's tree are removed.
- `--kind hub|spaces` without `--all`: usage error (exit 2). JSON `folder` has no `\\?\` prefix.
- Stops run in parallel: under wine `lpc --json stop --all` took 1.7 s for 6 servers (28.7 s in one warm run before).
- Wine rerun on the Mac (same harness, 0.1.0-pub binaries, nice 19): 18 pass, 0 fail.
