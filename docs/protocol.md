# Pack Protocol 1.0

LogicPacks packs follow **Pack Protocol 1.0**, an open format (Apache-2.0) that any agent, client or registry can implement.
`lp` is the reference client and api.logicpacks.io the reference registry.

The protocol defines:
- the files: `space.yaml`, `pack.yaml` (including routes and evidence fields), `spec/SPEC.md`, `outcome/checks.yaml`,
  `workflow.yaml`, `outcome/results.json` (run evidence), `outcome/reviews/*` (signed reviews)
- verification levels: L0 catalogued, L1 executed, L2 test-verified, L3 human-verified, L4 reproducible, plus `outcome_id`
- the registry HTTP API: identity, signed requests, discover, fetch, publish, invites, review, stats
- secret rules (values never in files, requests or logs) and the MCP tool names for agent access

The spec, JSON Schemas, OpenAPI file, conformance suite and a tiny reference reader live in the `pack-protocol` repository:

```sh
python3 conformance/run.py files ./my-space          # does a space/pack conform?
python3 conformance/run.py registry https://api.logicpacks.io
python3 conformance/run.py self-test
```

Spaces written by `lp push` pass `files`, api.logicpacks.io passes `registry` (17/17), and `lp pack lint` and the suite agree
on the protocol's valid and invalid examples. The details of the format are in [packs.md](packs.md).
