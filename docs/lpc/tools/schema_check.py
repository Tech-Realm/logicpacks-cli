"""A tiny stdlib JSON Schema checker for lpc's --json outputs (docs/lpc/schemas/*.schema.json). No jsonschema dependency.

It covers the subset gen_schemas.py writes (draft 2020-12 keywords): type (one or a list), properties, required,
additionalProperties (bool or schema), items, enum, const, minLength, anyOf, oneOf, if/then/else, $ref to "#/$defs/<name>".
Keys that start with "x-" (x-spec, x-drift, ...) and unknown keywords are ignored, like any validator does with annotations.

    from schema_check import validate, load
    problems = validate(obj, load("docs/lpc/schemas/whoami.schema.json"))   # [] when it fits
    # each problem: "$.credits.ai: expected number, got string"; a field the schema does not have:
    # "$.new_field: not in the schema (additionalProperties is false)"

    unknown_fields(obj, schema)   # top-level success fields the schema does not list (it allows them: a newer lpc may add some)

CLI: python docs/lpc/tools/schema_check.py [--strict] SCHEMA.json < output.json   (exit 0 fits, 1 with the problems on stderr;
--strict also counts a success field the schema does not list). stdin is read as UTF-8 on every OS.
"""
import json
import sys

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "null": lambda v: v is None,
}


def type_name(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _resolve(ref, root):
    if not ref.startswith("#/"):
        raise ValueError("only local $ref is supported: %r" % ref)
    node = root
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def _child(path, key):
    if isinstance(key, int):
        return "%s[%d]" % (path, key)
    return "%s.%s" % (path, key)


def validate(value, schema, root=None, path="$"):
    """[problem strings] for value against schema; [] when it fits."""
    root = schema if root is None else root
    if schema is True or schema == {}:
        return []
    if schema is False:
        return ["%s: not allowed here" % path]
    if "$ref" in schema:
        return validate(value, _resolve(schema["$ref"], root), root, path)
    p = []
    t = schema.get("type")
    if t is not None:
        ts = t if isinstance(t, list) else [t]
        if not any(_TYPES[x](value) for x in ts):
            return ["%s: expected %s, got %s" % (path, " or ".join(ts), type_name(value))]
    if "const" in schema and not _same(value, schema["const"]):
        p.append("%s: expected %s, got %s" % (path, json.dumps(schema["const"]), json.dumps(value)[:80]))
    if "enum" in schema and not any(_same(value, e) for e in schema["enum"]):
        p.append("%s: %s is not one of %s" % (path, json.dumps(value)[:80], ", ".join(json.dumps(e) for e in schema["enum"])))
    if isinstance(value, str) and "minLength" in schema and len(value) < schema["minLength"]:
        p.append("%s: shorter than %d characters" % (path, schema["minLength"]))
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for k in schema.get("required") or []:
            if k not in value:
                p.append("%s: missing (required)" % _child(path, k))
        extra = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                p += validate(v, props[k], root, _child(path, k))
            elif extra is False:
                p.append("%s: not in the schema (additionalProperties is false)" % _child(path, k))
            elif isinstance(extra, dict):
                p += validate(v, extra, root, _child(path, k))
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            p += validate(v, schema["items"], root, _child(path, i))
    if "anyOf" in schema:
        subs = [validate(value, s, root, path) for s in schema["anyOf"]]
        if all(subs):
            p.append("%s: fits none of anyOf (%s)" % (path, " | ".join("; ".join(s[:2]) for s in subs)))
    if "oneOf" in schema:
        subs = [validate(value, s, root, path) for s in schema["oneOf"]]
        n = sum(1 for s in subs if not s)
        if n != 1:
            p.append("%s: fits %d of oneOf, want exactly 1" % (path, n))
    if "if" in schema:
        if not validate(value, schema["if"], root, path):
            if "then" in schema:
                p += validate(value, schema["then"], root, path)
        elif "else" in schema:
            p += validate(value, schema["else"], root, path)
    return p


def unknown_fields(value, schema):
    """Top-level fields of a success object ("ok": true) that the file's success schema does not list (sorted)."""
    if not isinstance(value, dict) or value.get("ok") is not True:
        return []
    succ = (schema.get("$defs") or {}).get("success") or schema
    props = succ.get("properties") or {}
    return sorted(k for k in value if k not in props)


def _same(a, b):
    """JSON equality: true != 1, 1 == 1.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return a == b


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    strict = "--strict" in argv
    argv = [a for a in argv if a != "--strict"]
    if len(argv) != 1:
        sys.stderr.write("usage: schema_check.py [--strict] SCHEMA.json < output.json\n")
        return 2
    try:
        raw = getattr(sys.stdin, "buffer", None)
        text = raw.read().decode("utf-8-sig") if raw is not None else sys.stdin.read()
        obj = json.loads(text)
    except ValueError as e:                     # UnicodeDecodeError is a ValueError too
        sys.stderr.write("stdin is not UTF-8 JSON: %s\n" % e)
        return 1
    schema = load(argv[0])
    problems = validate(obj, schema)
    if strict:
        problems += ["$.%s: not listed in the schema (--strict)" % k for k in unknown_fields(obj, schema)]
    for x in problems:
        sys.stderr.write(x + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
