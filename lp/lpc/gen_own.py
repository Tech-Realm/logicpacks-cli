"""lpc gen on the own-key media registry (lp/mediaprov): bfl, ideogram, kling, localgen, luma, minimax, recraft, runway,
stability. Turns lpc gen's words (kind, prompt, --model, --size, --seconds, --ratio, --out) into one registry.generate
call, picks the provider from the keys this computer has, writes the files where lpc gen writes them, and returns the
registry's normalized result plus the keys lpc gen always printed (file, label, own_key, credits, bytes).

    from lp.lpc import gen_own
    gen_own.enabled()                          LPC_GEN_REGISTRY=1 turns it on inside lpc gen (default off until M4 flips it)
    gen_own.models("image")                    every registry model for that kind, each with has_key / key_source
    gen_own.handles("own:bfl/flux-dev")        True for registry ids ("own:<p>/<m>", "local:...") and bare provider names
                                               ("bfl"); everything else ("<p>/<m>", bare model names) stays with credits
    gen_own.resolve("image", "bfl")            the catalog entry it would run (provider name -> its first model of the kind)
    gen_own.auto("image")                      the model id it would pick with no --model, or None
    gen_own.key_names("image")                 the key names that would serve that kind (for hints), never values
    gen_own.generate("image", "a fox", model="bfl", out="fox.png", on_progress=cb)
        -> {"ok", "provider", "model", "kind", "route": "own", "files": [...], "job", "credits": 0, "elapsed_s",
            "file", "bytes", "label", "provider_label", "own_key": True, "note"?}
        The registry adapters wait for the file: wait=False is a usage error (no job to hand back). on_progress(state,
        None) is called when the job starts and after every poll. -o FILE.jpg asks providers that can (BFL, Stability AI)
        for that format; when a provider sends another type anyway the file keeps -o's name with the real extension
        and "note" says so. Several --ref pictures go to models that take several (Ideogram); elsewhere it is one.
    Raises lp.mediaprov.contract.MediaError (its .lpc_code / .exit_code follow lp/lpc/out.py).

Keys: the environment, then this computer's vault (under the names in registry.providers(), e.g. BFL_API_KEY); values
are read only for the call, never printed or returned. localgen needs no key: it is picked automatically only when a
ComfyUI / Automatic1111 server answers on this computer. Nothing here calls the LogicPacks API.
"""
import mimetypes
import os
import shutil
import tempfile
import time

FLAG = "LPC_GEN_REGISTRY"


def enabled():
    return (os.environ.get(FLAG) or "").strip().lower() in ("1", "true", "yes", "on")


def _reg():
    from ..mediaprov import registry
    return registry


def _contract():
    from ..mediaprov import contract
    return contract


def _key_source(pid, p):
    """"local" | "env" | "vault" | None. Never the value."""
    reg = _reg()
    if p.get("local"):
        return "local"
    if reg.key_for(pid, vault=False) is not None:
        return "env"
    if reg.key_for(pid) is not None:
        return "vault"
    return None


def _sources():
    reg = _reg()
    return {pid: _key_source(pid, p) for pid, p in reg.catalog()["providers"].items()}


def models(kind=None):
    """Every registry model for kind (all kinds when None), in lpc gen's listing shape, with has_key and key_source."""
    reg = _reg()
    provs = reg.catalog()["providers"]
    src = _sources()
    out = []
    for m in reg.models(kind):
        p = provs[m["provider"]]
        has = src[m["provider"]] is not None
        e = {"id": m["id"], "kind": kind if kind in m["kinds"] else m["kind"], "kinds": m["kinds"], "label": m["label"],
             "note": m.get("note") or None, "provider": m["provider"], "provider_label": p["label"], "has_key": has,
             "key_source": src[m["provider"]], "keys": list(p["keys"]), "keys_all": p["keys_all"], "local": p["local"],
             "own": True, "local_own": True, "registry": True, "available": has, "credits": {}, "resolutions": []}
        if m.get("needs_image"):
            e["needs_image"] = True
        out.append(e)
    return out


def handles(model):
    """Is this --model a registry model (own:<provider>/..., local:...) or a registry provider's bare name? An unprefixed
    "<provider>/<model>" is NOT: LogicPacks credits ids look like that, and a credits id must never run on an own key."""
    m = str(model or "").strip()
    if not m:
        return False
    reg = _reg()
    if m in reg.ADAPTERS or m.startswith("local:"):
        return True
    return m.startswith("own:") and "/" in m[4:] and m[4:].split("/", 1)[0] in reg.ADAPTERS


def _bad(msg, hint=None, **kw):
    return _contract().MediaError("bad_input", msg, hint=hint, **kw)


def _first_for(pid, kind, with_image=False):
    for m in _reg().models(kind, provider=pid):
        if with_image or not m.get("needs_image"):
            return m
    return None


def resolve(kind, model=None, with_image=False):
    """The catalog entry lpc gen <kind> --model <model> runs. Raises MediaError (bad_input / not_found / no_key)."""
    reg = _reg()
    if model is None:
        mid = auto(kind, with_image=with_image)
        if mid is None:
            raise _no_key_at_all(kind)
        model = mid
    m = str(model).strip()
    if m in reg.ADAPTERS:
        e = _first_for(m, kind, with_image)
        if e is None:
            kinds = reg.catalog()["providers"][m]["kinds"]
            other = [k for k in kinds if k != kind]
            if not reg.models(kind, provider=m) and other:
                raise _bad("%s makes only %s here" % (reg.catalog()["providers"][m]["label"], " and ".join(other)),
                           hint="lpc gen %s --model %s" % (other[0], m), provider=m)
            raise _bad("every %s %s model here needs a start picture" % (m, kind),
                       hint="lpc gen %s --model %s --start picture.png" % (kind, m), provider=m)
        return e
    e = reg.find(m)
    if kind not in e["kinds"]:
        raise _bad("%s makes %s, not %s" % (e["id"], " and ".join(e["kinds"]), kind),
                   hint="lpc gen %s --model %s" % (e["kinds"][0], e["id"]), provider=e["provider"], model=e["id"])
    if e.get("needs_image") and not with_image:
        raise _bad("%s needs a start picture" % e["id"], hint="lpc gen %s --model %s --start picture.png" % (kind, e["id"]),
                   provider=e["provider"], model=e["id"])
    return e


def _local_up():
    try:
        from ..mediaprov import localgen
        return bool(localgen.detect(timeout=0.4))
    except Exception:
        return False


def auto(kind, with_image=False, local=True):
    """The first model of kind on a provider this computer has a key for (registry order), else a local server's
    model when one answers (images only), else None."""
    reg = _reg()
    src = _sources()
    for pid in reg.ADAPTERS:
        if pid == "localgen" or src.get(pid) is None:
            continue
        e = _first_for(pid, kind, with_image)
        if e is not None:
            return e["id"]
    if local and kind == "image" and _local_up():
        e = _first_for("localgen", kind, with_image)
        if e is not None:
            return e["id"]
    return None


def key_names(kind):
    """The key name each own-key registry provider for kind reads (both names when it needs both). Never values."""
    names = []
    for p in _reg().catalog()["providers"].values():
        if not p["local"] and kind in p["kinds"]:
            names.append(" + ".join(p["keys"]) if p["keys_all"] else p["keys"][0])
    return names


def _no_key_at_all(kind):
    names = key_names(kind)
    return _contract().MediaError(
        "no_key", "no own key for a %s provider on this computer (%s), and no local image server answers"
        % (kind, ", ".join(names)), hint="set %s in the environment, or keep it in this computer's vault under that name" % names[0])


# -o's extension -> the output format the providers that take one can send (others send what they send)
_FORMATS = {"bfl": {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"},
            "stability": {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}}


def _ticker(on_progress, label):
    """A sleep for the adapters' poll loops that also tells lpc gen how long it has waited (real time.sleep inside)."""
    t0 = time.monotonic()

    def sleep(s):
        time.sleep(s)
        try:
            on_progress("waiting on %s, %ds" % (label, time.monotonic() - t0), None)
        except Exception:
            pass
    return sleep


def _opts(kind, ratio, seconds, size, image):
    o = {}
    if ratio:
        o["ratio"] = ratio
    if size:
        o["size"] = size
    if seconds is not None and kind == "video":
        o["seconds"] = seconds
    if image:
        o["image"] = os.path.abspath(os.path.expanduser(image))
    return o


def _ext_of(path, kind):
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    return ext or ("png" if kind == "image" else "mp4")


def _targets(files, kind, prompt, out, folder):
    """Where each result file goes: -o for the first (then -o's name with -2, -3 ...), else creative/<kind>s/<time>-<words>."""
    from .. import ownmedia
    paths = []
    for i, f in enumerate(files):
        ext = _ext_of(f["path"], f.get("kind") or kind)
        if out:
            o = os.path.abspath(os.path.expanduser(out))
            if i:
                stem, oext = os.path.splitext(o)
                o = "%s-%d%s" % (stem, i + 1, oext or "." + ext)
            paths.append(o)
        else:
            p = ownmedia.out_path(None, f.get("kind") or kind, prompt, ext, folder)
            while p in paths:                                     # same second, same words: out_path would repeat
                stem, pext = os.path.splitext(p)
                p = "%s-%d%s" % (stem, len(paths) + 1, pext)
            paths.append(p)
    return paths


def generate(kind, prompt, model=None, out=None, ratio=None, seconds=None, size=None, refs=(), start=None, folder=None,
             timeout=None, key=None, http=None, wait=True, on_progress=None):
    """Run it on the registry and save where lpc gen saves. Raises MediaError."""
    reg = _reg()
    if kind not in ("image", "video"):
        raise _bad("lpc gen makes an image or a video, not %r" % (kind,))
    if not isinstance(prompt, str) or not prompt.strip():
        raise _bad('a prompt is needed: lpc gen %s "what it shows"' % kind)
    pics = ([start] if start else []) + [r for r in (refs or ()) if r]
    for pic in pics:
        if not os.path.isfile(os.path.expanduser(pic)):
            raise _bad("no picture at %s" % pic, hint="--start and --ref take a picture file on this computer")
    e = resolve(kind, model, with_image=bool(pics))
    prov = reg.catalog()["providers"][e["provider"]]
    if not wait:
        raise _bad("--no-wait works on LogicPacks credits models only: %s on your own key waits for the file" % e["label"],
                   hint="drop --no-wait (the file is saved when the job is done), or start it on credits: "
                        "lpc gen %s --credits --no-wait" % kind, provider=e["provider"], model=e["id"])
    many = e["provider"] == "ideogram"                                    # style references, up to 3
    if len(pics) > 1 and not many:
        raise _bad("%s takes one picture (a --start frame or one --ref), got %d" % (e["label"], len(pics)),
                   hint="keep one picture, or use a model that takes several (--model ideogram)", provider=e["provider"],
                   model=e["id"])
    if out:
        dest_dir = os.path.dirname(os.path.abspath(os.path.expanduser(out)))
    else:
        dest_dir = os.path.join(os.path.abspath(folder or "."), "creative", "images" if kind == "image" else "videos")
    try:
        os.makedirs(dest_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix=".lpc-gen-", dir=dest_dir)        # same disk as the target: a rename, no copy
    except OSError as x:
        raise _bad("cannot write to %s: %s" % (dest_dir, x.strerror or x), provider=e["provider"], model=e["id"],
                   hint="pick a folder you can write to (-o FILE), or run lpc gen from one")
    try:
        kw = {}
        if timeout is not None:
            kw["timeout"] = timeout
        if http is not None:
            kw["http"] = http
        if on_progress is not None:
            kw["sleep"] = _ticker(on_progress, prov["label"])
            try:
                on_progress("starting on %s" % prov["label"], None)
            except Exception:
                pass
        o = _opts(kind, ratio, seconds, size, None if many else (pics or [None])[0])
        if many and pics:
            o["images"] = [os.path.abspath(os.path.expanduser(p)) for p in pics]
        fmt = _FORMATS.get(e["provider"], {}).get(os.path.splitext(out or "")[1].lower()) if kind == "image" else None
        if fmt:
            o["output_format"] = fmt
        r = reg.generate(e["id"], prompt, o, key=key, out_dir=work, **kw)
        files = [f for f in r.get("files") or [] if f.get("path") and os.path.isfile(f["path"])]
        if not files:
            raise _contract().MediaError("provider", "%s answered without a file" % prov["label"], provider=e["provider"],
                                         model=e["id"], job=r.get("job"))
        notes = []
        for f, dest in zip(files, _targets(files, kind, prompt, out, folder)):
            try:                                                          # the bytes say the type, not the name
                with open(f["path"], "rb") as fh:
                    f["mime"] = _contract()._sniff(fh.read(32)) or f.get("mime")
            except OSError:
                pass
            asked = mimetypes.guess_type(dest)[0]
            real = _contract()._EXT.get(f.get("mime"))
            if asked and real and asked != f.get("mime"):                # x.jpg but PNG bytes: the name tells the truth
                stem = os.path.splitext(dest)[0]
                if out:
                    notes.append("%s sent %s, so it was saved as %s, not %s" % (prov["label"], f["mime"],
                                                                               os.path.basename(stem + real),
                                                                               os.path.basename(dest)))
                dest = stem + real
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(f["path"], dest)
            f["path"] = dest
        r["files"] = files
    finally:
        shutil.rmtree(work, ignore_errors=True)                           # only the folder made just above
    first = files[0]
    d = dict(r, model=e["id"], file=first["path"], bytes=first.get("bytes"), label=e["label"],
             provider_label=prov["label"], own_key=True, credits=0)
    if notes:
        d["note"] = "; ".join(notes)
    return d
