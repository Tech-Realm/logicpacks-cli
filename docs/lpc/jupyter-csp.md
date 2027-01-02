# Jupyter in the hub: which frame-ancestors policy (decision input for M3)

The hub's Jupyter tile shows JupyterLab in an `<iframe>` on the hub page. The hub page runs on
`http://127.0.0.1:<hub port>` and JupyterLab on `http://127.0.0.1:<jupyter port>`. The ports differ, so these are two
origins. A browser only shows JupyterLab in a frame when its `Content-Security-Policy: frame-ancestors ...` allows
**every** ancestor in the frame chain. This page compares the two policies we could ship and gives the test evidence.
The hub wiring (`lpws src/hub.rs`, `web/hub/`) belongs to M3. Nothing on this branch changes it.

## The two options

| | A: `frame-ancestors 'self'` (Jupyter's default) | B: `frame-ancestors 'self' http://127.0.0.1:<hub port>` (what `lp.jupyterlocal` sends) |
| --- | --- | --- |
| How | nothing to configure: jupyter_server sends `frame-ancestors 'self'; report-uri /api/security/csp-report` | `--ServerApp.tornado_settings={"headers":{"Content-Security-Policy": ...}}`, set by `lp.jupyterlocal start --hub-origin` |
| Hub tile iframe | **blocked**. The tile has to open JupyterLab in a new tab instead. | **loads** |
| Other site framing JupyterLab (another port, or `localhost` instead of `127.0.0.1`) | blocked | blocked (only the exact hub origin is listed) |
| JupyterLab's own nested frames (`files/` HTML/PDF viewers) | load | load (`'self'` is kept) |
| Hub restarts on a new port | nothing to change | jupyterlocal sees a different origin and restarts Jupyter, so the header matches the new port |
| Clickjacking exposure | none | only the hub page, which already holds the pair token |

A control case, "hub origin only" (`frame-ancestors http://127.0.0.1:<hub port>` without `'self'`), shows why `'self'`
has to stay in B. JupyterLab loads in the hub, but a `files/` page that JupyterLab frames inside itself is refused,
because its ancestors are JupyterLab (the Jupyter origin) and then the hub.

**Recommendation: B.** It is the only option where the tile works in the page, and it is no wider than A for any
origin except the hub's own. If M3 chooses A, the tile must open `url` in a new tab (`target=_blank`). No iframe.

For either option, the hub page also needs `frame-src http://127.0.0.1:<jupyter port>` (or `http://127.0.0.1:*`) in
its own CSP. Today it has only `default-src 'self'`, which blocks the iframe on the hub side too. Keep
`frame-ancestors 'none'` for the hub page itself. See docs/dev/lpc-jupyter-tile-wiring.md.

## What else the e2e checks (both options)

- The token is required. `/api/status` answers 403 with no token or a wrong one, and 200 with the right one. `/lab`
  with no token sends you to `/login`. The token is not on any process command line (it goes in `JUPYTER_TOKEN`) and
  not in the log.
- Loopback only. `--ip=127.0.0.1`, and a connection to the machine's LAN address is refused. jupyter_server refuses a
  non-loopback `Host` header with 403 (`evil.example`, `192.0.2.7`), which blocks DNS rebinding. `127.0.0.1` and
  `localhost` Host headers pass.
- No `X-Frame-Options` header on any response. It would override CSP in older browsers and block every frame.
- API responses add `; default-src 'none'` and `files/` responses add `; sandbox allow-scripts` after our
  frame-ancestors. Both come from jupyter_server and are kept.

## The test

`tests/lpc_e2e/test_jupyter_frame.py`, real commands only:

1. `python -m lp.uvboot ensure --json` with no uv on PATH downloads the pinned, sha256-checked uv 0.14.0 into a temp
   LP_HOME.
2. `python -m lp.jupyterlocal start --json --root DIR --port 0 --hub-origin http://127.0.0.1:<hub port> --uv <that uv>`
   (B). It also starts one server with no hub origin (A) and one hub-only control server.
3. A stand-in hub page server on the hub origin and a foreign page server on another port. Each serves a page with one
   iframe to the JupyterLab URL.
4. HTTP checks (headers, token, Host, LAN) run on any machine. The headless Chromium checks (Playwright) run on Linux
   only and never on the Mac. The build host run is `tests/lpc_e2e/box_jupyter_frame.sh [commit] [evidence.json]`:
   Playwright image, lpd-internal.slice, nice 19, 2 CPUs, load gate 30 (paused over 40). It sets
   `LP_FRAME_REQUIRE_BROWSER=1`, so a missing browser fails the run instead of skipping.

Switches: `LP_JUPYTER_REAL=1` (opt-in), `LP_FRAME_BROWSER=0|1`, `LP_FRAME_REQUIRE_BROWSER=1`, `LP_FRAME_EVIDENCE=<file>`.

The e2e is opt-in: without `LP_JUPYTER_REAL=1` the whole class skips, so plain `python -m unittest discover -s tests`
(the public CI matrix and `scripts/export-oss.sh`) never downloads uv or JupyterLab or starts servers. Even with it, it
skips on Windows (the process and PATH checks are POSIX) and when run as root (see the root note below). Run it by hand:
`LP_JUPYTER_REAL=1 python3 -m unittest tests.lpc_e2e.test_jupyter_frame -v`.

Merge order: this branch sits on `lpc/wf-uv-jupyter-bundle` (uvboot, jupyterlocal `--hub-origin`). Merge that branch into
`lpc/main` first; merging this one alone also brings in the whole bundle.

## Evidence

### Mac (HTTP part, 2027-01-01, py3.12, jupyterlab from PyPI through the pinned uv 0.14.0): 5 OK, 2 browser tests skipped by rule

| Request | Status | Content-Security-Policy | X-Frame-Options |
| --- | --- | --- | --- |
| B `/lab?token=` | 200 | `frame-ancestors 'self' http://127.0.0.1:56871` | none |
| B `/lab` (Authorization header) | 200 | `frame-ancestors 'self' http://127.0.0.1:56871` | none |
| B `/api/status` | 200 | `frame-ancestors 'self' http://127.0.0.1:56871; default-src 'none'` | none |
| B `/files/inner.html` | 200 | `frame-ancestors 'self' http://127.0.0.1:56871; sandbox allow-scripts` | none |
| A `/lab?token=` | 200 | `frame-ancestors 'self'; report-uri /api/security/csp-report` | none |
| control `/lab?token=` | 200 | `frame-ancestors http://127.0.0.1:56871` | none |

Token: no token 403, wrong token 403, right token 200, `/lab` with no token 302 to login, not in argv, not in the log.
Host: `127.0.0.1` 200, `localhost` 200, `evil.example` 403. LAN connect refused. Start time: 113 s for the first start
(uv fetched jupyterlab into an empty cache), 2.6 s for each later server.

### Build host (browser part)

2027-01-02, build host, docker `mcr.microsoft.com/playwright/python:v1.57.0-noble` (Chromium 1200 headless, py3.12.3, user
pwuser), `tests/lpc_e2e/box_jupyter_frame.sh`: **7/7 OK**. This covers the HTTP checks above again on Linux, plus the
browser checks. Hub origin `http://127.0.0.1:33605`, foreign page `http://127.0.0.1:39269`.

| Frame | Policy on JupyterLab | Result | What Chromium said / the frame URL |
| --- | --- | --- | --- |
| hub page -> lab | B | **loaded** (`.jp-LabShell`, title JupyterLab, 4 s) | `http://127.0.0.1:44291/lab`, no console refusal |
| foreign page (other port) -> lab | B | **blocked** | `chrome-error://chromewebdata/`; "Framing 'http://127.0.0.1:44291/' violates the following Content Security Policy directive: "frame-ancestors 'self' http://127.0.0.1:33605". The request has been blocked." |
| `http://localhost:<hub port>` -> lab | B | **blocked** (another host is another origin) | same refusal |
| hub -> lab -> `files/inner.html` | B | **loaded** (title inner-ok) | the `'self'` in B allows JupyterLab's own nested frames |
| hub page -> lab | A | **blocked** | "... violates ... "frame-ancestors 'self'". The request has been blocked." |
| lab as a top-level tab | A | loaded | |
| hub page -> lab | control: hub only | loaded | |
| hub -> lab -> `files/inner.html` | control: hub only | **blocked** | `chrome-error://chromewebdata/`: without `'self'`, JupyterLab cannot frame its own files |

Start times on the build host: 20 s for B (empty uv cache), about 6 s for A and the control.

Something found on the way, not changed here (it is jupyterlocal's job, not M3's): jupyter_server refuses to run as root
without `--allow-root`, so `lp.jupyterlocal start` exits 1 ("Running as root is not recommended") for a Linux user
running as root, in a container for example. The build host run uses the image's normal user, and the e2e skips as root. A possible fix is to add
`--allow-root` when `os.geteuid() == 0`.
