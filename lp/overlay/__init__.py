"""keyd API overlay rules: per-dev allow/deny over provider API operations, quotas and the owner's call log.

  catalog.py   provider catalogs (Stripe, OpenAI shipped; any OpenAPI spec importable) and the op matcher
  engine.py    request normalisation + rule evaluation (pure functions)
  policy.py    signed per-key policy files ~/.logicpacks/overlay/<KEY>.json, rules, profiles, quotas
  calllog.py   the owner's call log ~/.logicpacks/calls/<day>.jsonl (metadata only, never values or bodies)
  ui.py        `lp ui`: a local page served by keyd (Keys / Devs / Rules / Calls)

No policy file for a key = the behaviour before overlays existed (allowed hosts only).
"""
OVERLAY_VERSION = 1
