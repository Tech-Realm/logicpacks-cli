"""lpc: the local LogicPacks command (`lpc .`, `lpc code .`, ...). Thin: it makes sure the native binaries for this
computer are there (lp/lpc/binaries.py), keeps one server per folder per kind (lp/lpc/registry.py) and routes commands
(lp/lpc/main.py; commands other parts fill in live in lp/lpc/cmd_<name>.py).

Startup speed matters: nothing here imports the lp CLI or heavy modules; `lpc --version` and the reuse path stay light.
"""
