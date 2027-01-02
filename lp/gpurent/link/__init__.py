"""lpc gpu "GPU connected" (M17): what to put on a rented GPU besides a terminal.

Modes: terminal (today), sync (folder up, live two-way sync, bring back on stop), note (GPU-ACCESS.md + .lpc/gpu.json for agents),
move (the lpc session itself moves to the GPU and comes back). Contract: release-window/M17-CONTRACT.md (kept in sync with this).

Modules (one owner each):
  filesel   which files may leave this computer (ignores + the hard secret denylist)
  remote    Remote: the rental's ssh, built on lp.gpurent.keys (ssh_cmd/opts); argv helpers for ssh/rsync/tar
  xfer      push / pull (rsync, tar-over-ssh fallback)
  watch     SyncLoop: live two-way sync + conflicts (.lpc/conflicts/, .lpc/conflicts.log)
  note      GPU-ACCESS.md + .lpc/gpu.json
  modes     the chooser (menu / flags / no-TTY default note), run and on_stop per mode
  move      --move: remote lpc install, workspace state sync, port forward, hub hand-off
"""
MODES = ("terminal", "sync", "note", "move")
