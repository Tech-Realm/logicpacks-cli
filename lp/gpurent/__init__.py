"""lpc gpu: rent a GPU with the user's own provider key (or LogicPacks credits when that API answers) and open a terminal on it.

    lpc gpu RTX4090          cheapest reliable offer -> price + one confirm -> live status -> interactive ssh -> "Stop the GPU?"
    lpc gpu ls | stop <id>|--all | ssh <id> | prices <gpu> | connect vast

Layout:
  providers.py  the provider interface (Vast now; RunPod and the LogicPacks pool plug in behind the same calls)
  keys.py       the user's ssh key (~/.logicpacks/ssh/id_ed25519) and ssh argv (OpenSSH, also the one built into Windows)
  records.py    local record of every rental (the lp machine store, so `lpc gpu ls` and lp's reaper find it after a crash)
                and the hub hand-off files (~/.logicpacks/hub/sessions/<id>.json)
  session.py    the interactive flow
  connect.py    `lpc connect vast`: the key goes into the local vault, never printed
  cli.py        argv -> the above; main(argv) is what `lpc gpu ...` calls

Safety: every Vast box runs lp-guard (idle stop after N minutes, default 30, and a hard deadline), the record is written
before the provider is asked to rent, and the session never ends without saying what still runs and what it costs.
"""
