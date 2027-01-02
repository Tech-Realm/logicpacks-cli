# lpc JSON Schemas

One JSON Schema (draft 2020-12) per `lpc` command and sub-command, for what it prints with `--json`:
`<command>.schema.json` and `<command>.<sub>.schema.json` (`keys own ls` is `keys.own-ls.schema.json`). `index.json` maps
every form to its file. The `$id`s are names (`urn:logicpacks:lpc:schemas:...`), not URLs: the files live here.

Each file covers both outcomes of the one JSON object lpc prints:

- `"ok": true`: the command's fields (`$defs.success`). `x-spec` is the field's description from `lpc agent-help`,
  `x-not-in-spec` marks a field the command prints but does not document yet.
- `"ok": false`: lpc's error object (`$defs.error`, also `error.schema.json`):
  `{"ok": false, "error": {"code": "<exit name>", "message": "...", "hint": "..."}, "exit_code": N, "command": "..."}`.
  `error.code` is the name of the exit code (`lpc agent-help --json` has the table).

The success schemas are lenient on purpose, because they are learned from offline runs that never reach every code path
(a real deploy, a signed-in account, a running server):

- other fields may appear (a newer lpc, a path no offline run took): `additionalProperties` is true. The known fields are
  listed in `x-strict-properties`; `schema_check.py --strict` reports any other field.
- a listed field may be `null`; integers are typed `number`; a field only ever seen as `null` has no type constraint.
- only `ok` is sure to be there, plus SPEC fields every success printed in two or more scenarios (`required`).
- `"x-unverified": true` marks a form no offline run saw succeed (deploy, push, share, update, mail, gpu connect, ...): its
  fields come from the SPEC alone.

`help.schema.json` covers `lpc CMD [SUB] --help --json`.

Check an output without any dependency:

    lpc whoami --json | python docs/lpc/tools/schema_check.py docs/lpc/schemas/whoami.schema.json

The files are generated: `python docs/lpc/tools/gen_schemas.py` reads the SPEC of every command and runs each form offline
to learn the real field types. Do not edit them by hand. `tests/test_lpc_json_schemas.py` runs every form with `--json` and
fails, naming the field, when an output has the wrong type or shape; a field the schema does not list is printed as a
"schemas are stale" notice with the observations to regenerate from (red only with `LPC_SCHEMA_STRICT=1`), so a merge that
adds output fields stays green. After a merge that adds fields, regenerate: save the printed observations and run
`python docs/lpc/tools/gen_schemas.py --from FILE`.
