"""Chat, pictures, video and models for the SDK, on lp/aiapi.py (the same core `lp ask / image / video / models` use)."""
import asyncio
import base64
import functools
import inspect
import json
import os
import sys
import time
import typing

from ._base import STATE, Error, Info, Table, lp_call, mocked, notebook, say

__all__ = ["chat", "achat", "Chat", "Reply", "image", "aimage", "images", "video", "avideo", "models", "use_model", "estimate",
           "Image", "Video", "ImageGrid"]


def _api():
    mocked()
    from lp import aiapi
    return aiapi


def _to_thread(fn, *a, **kw):
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(None, functools.partial(fn, *a, **kw))


# ------------------------------------------------------------------ models
class Models(Table):
    columns = ["id", "label", "kind", "price", "pays"]


def _price_text(m):
    if m.get("own_key"):
        return "your own key"
    t = m.get("payg_usd") or m.get("price_usd") or {}
    if m["kind"] == "chat":
        if isinstance(t.get("in"), (int, float)):
            return "$%s in / $%s out per 1M tokens" % (t["in"], t["out"])
        return "plan usage" + (" (%s%% left)" % m["left_pct"] if m.get("left_pct") is not None else "")
    tiers = {k: v for k, v in t.items() if isinstance(v, (int, float))}
    return ", ".join("%s $%s" % (k, v) for k, v in tiers.items()) + (" per %s" % m.get("unit") if tiers else "")


def models(kind=None, refresh=False):
    """The models you can use now, as a list of dicts (pandas.DataFrame(lpc.models()) works; .df() too).

    kind: "chat", "image", "video", "embedding" or None for all. Each row: id, label ("Smarter", "Default", ...), kind, price, pays
    ("credits", "plan", or "own key: <provider>"), vision. Your own keys (lpc.keys.add_own) add rows that cost no credits."""
    rows = lp_call(_api().models, kind, refresh)
    out = Models()
    for m in rows:
        pays = "own key: " + m["own_key"] if m.get("own_key") else "pack owner" if m.get("pack_key") else \
            "plan" if m["kind"] == "chat" and not isinstance((m.get("payg_usd") or m.get("price_usd") or {}).get("in"), (int, float)) else "credits"
        out.append(Info(id=m["id"], label=m.get("label") or "", kind=m["kind"], price=_price_text(m), pays=pays, vision=m.get("vision"),
                        available=m.get("available"), _raw=m))
    return out


def use_model(chat=None, image=None, video=None):
    """Set the default models for this Python session (labels like "smarter" or ids). Checked against your models now.
    Returns the defaults."""
    a = _api()
    if chat and str(chat).strip().lower() == "auto":
        STATE["chat_model"] = None
    elif chat:
        lp_call(a.resolve, chat, "chat")
        STATE["chat_model"] = chat
    if image:
        lp_call(a.resolve, image, "image")
        STATE["image_model"] = image
    if video:
        lp_call(a.resolve, video, "video")
        STATE["video_model"] = video
    return Info(chat=STATE["chat_model"] or "auto", image=STATE["image_model"] or "(cheapest)", video=STATE["video_model"] or "(cheapest)")


# ------------------------------------------------------------------ chat
class Reply(str):
    """The answer's text (it is a str), plus .message, .usage, .model, .charged_usd, .tool_calls and .messages (the whole exchange)."""

    def __new__(cls, text, **kw):
        s = super().__new__(cls, text or "")
        s.__dict__.update(kw)
        return s

    @property
    def text(self):
        return str(self)

    def _repr_markdown_(self):
        return str(self)


def _schema_type(t):
    origin = getattr(t, "__origin__", None)
    if t in (int,):
        return {"type": "integer"}
    if t in (float,):
        return {"type": "number"}
    if t in (bool,):
        return {"type": "boolean"}
    if t in (list, tuple) or origin in (list, tuple):
        args = getattr(t, "__args__", None) or ()
        return {"type": "array", "items": _schema_type(args[0]) if args else {}}
    if t in (dict,) or origin is dict:
        return {"type": "object"}
    if origin is typing.Union:
        rest = [x for x in t.__args__ if x is not type(None)]
        return _schema_type(rest[0]) if rest else {"type": "string"}
    if origin is typing.Literal if hasattr(typing, "Literal") else False:
        return {"type": "string", "enum": list(t.__args__)}
    return {"type": "string"}


def tool_schema(fn):
    """An OpenAI tool schema from a Python function: its name, the first paragraph of its docstring, typed parameters.
    A parameter without a default is required. "Args:" lines in the docstring describe parameters."""
    if isinstance(fn, dict):
        return fn
    sig = inspect.signature(fn)
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    doc = inspect.getdoc(fn) or ""
    desc = doc.split("\n\n")[0].strip()
    pdesc = {}
    for line in doc.splitlines():
        line = line.strip()
        if ":" in line and line.split(":")[0].split(" ")[0] in sig.parameters:
            k, v = line.split(":", 1)
            pdesc[k.split(" ")[0]] = v.strip()
    props, req = {}, []
    for name, p in sig.parameters.items():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        s = _schema_type(hints.get(name, str))
        if name in pdesc:
            s["description"] = pdesc[name]
        props[name] = s
        if p.default is p.empty:
            req.append(name)
    return {"type": "function", "function": {"name": fn.__name__, "description": desc or fn.__name__,
                                             "parameters": {"type": "object", "properties": props, "required": req}}}


class _Stream:
    """Where a streamed answer goes: one updating Markdown output in a notebook, the terminal otherwise."""

    def __init__(self, on_text=None, show=True):
        self.parts, self.user, self.show, self.h = [], on_text, show, None
        self.nb = show and notebook()
        self.last = 0

    def __call__(self, t):
        self.parts.append(t)
        if self.user:
            self.user(t)
        if not self.show:
            return
        if self.nb:
            from IPython.display import Markdown, display
            if self.h is None:
                self.h = display(Markdown(""), display_id=True)
            if time.time() - self.last > 0.08:
                self.h.update(Markdown("".join(self.parts)))
                self.last = time.time()
        else:
            sys.stdout.write(t)
            sys.stdout.flush()

    def end(self):
        if self.nb and self.h is not None:
            from IPython.display import Markdown
            self.h.update(Markdown("".join(self.parts)))
        elif self.show and self.parts and not self.nb:
            sys.stdout.write("\n")
            sys.stdout.flush()


def _messages(messages, images=None, files=None, system=None):
    a = _api()
    msgs = a.to_messages(messages, system=system)
    extra = list(images or []) + list(files or [])
    if extra:
        last = msgs[-1]
        if last.get("role") != "user":
            msgs.append(a.user(*extra))
        else:
            c = last.get("content")
            parts = [{"type": "text", "text": c}] if isinstance(c, str) else list(c or [])
            parts += [lp_call(a.part, x) for x in extra]
            msgs[-1] = dict(last, content=parts)
    else:            # pictures given inside a plain list of mixed items, e.g. [ "what is this?", "cat.png" ]
        msgs = [dict(m, **lp_call(a.user, *m["content"])) if m.get("role") == "user" and isinstance(m.get("content"), (list, tuple)) and
                not all(isinstance(p, dict) for p in m["content"]) else m for m in msgs]
    return msgs


def estimate(messages, model=None, max_tokens=1000, images=None, files=None):
    """What one chat answer could cost at most (no call is made): {model, tokens_in, tokens_out_max, usd_max, note}."""
    return Info(lp_call(_api().chat_price, _messages(messages, images, files), model or STATE["chat_model"], max_tokens))


def chat(messages, model=None, stream=True, images=None, files=None, tools=None, system=None, max_tokens=None, temperature=None,
         dry_run=False, on_text=None, show=True, max_tool_rounds=8, _backend=None, **opts):
    """Ask a model. messages: a prompt string, a message dict or a list of them (OpenAI format).

    model: "smarter", "default", or any id from lpc.models("chat"). None: lpc.use_model's, else "auto": Smarter, else Default,
      else the first chat model your account can use; a model the gateway refuses for your account (no $1 plan, a Priority model)
      then moves on to the next usable one and says so. A model you name stays: its refusal is an Error naming the usable ones.
    images / files: pictures (paths, URLs, bytes, PIL images) and documents (PDF, text) added to the last user message.
    tools: Python functions (or OpenAI tool dicts). The model may call them; they run here, their results go back, until it answers.
    stream: show the answer as it comes (notebook: one live Markdown output; terminal: printed). show=False keeps it quiet.
    dry_run: make no call; return the price estimate instead.
    Returns a Reply (a str with .usage, .charged_usd, .model, .messages, .tool_calls)."""
    msgs = _messages(messages, images, files, system)
    model = model or STATE["chat_model"]
    if dry_run:
        return estimate(msgs, model, max_tokens or 1000)
    a = _api()
    call = _backend or a.chat       # lpc.ai routes own-key and local models here (same tool loop and streaming)
    fns = {}
    schemas = None
    if tools:
        schemas = []
        for t in tools:
            s = tool_schema(t)
            schemas.append(s)
            if callable(t):
                fns[s["function"]["name"]] = t
    opts.update(max_tokens=max_tokens, temperature=temperature)
    spent, usage, calls_made = 0.0, {}, []
    for _ in range(max_tool_rounds + 1):
        sink = _Stream(on_text, show) if stream else None
        r = lp_call(call, msgs, model=model, on_text=sink, tools=schemas, **opts)
        if sink:
            sink.end()
        if r.get("note") and show:
            say("(%s)" % r["note"])
        if not model:
            model, opts["fallback"] = r["model"], True     # the tool rounds go on with the model that answered
        spent += r["charged_usd"] or 0
        for k, v in (r["usage"] or {}).items():
            if isinstance(v, (int, float)):
                usage[k] = usage.get(k, 0) + v
        m = r["message"]
        msgs.append({k: v for k, v in m.items() if k in ("role", "content", "tool_calls")})
        tcs = m.get("tool_calls") or []
        if not tcs or not fns:
            break
        for tc in tcs:
            f = tc.get("function") or {}
            name = f.get("name")
            try:
                args = json.loads(f.get("arguments") or "{}")
                if name not in fns:
                    raise Error("no tool called %s" % name)
                res = fns[name](**args)
                out = res if isinstance(res, str) else json.dumps(res, default=str)
            except Exception as e:   # noqa: BLE001 - the model sees the error and may try again
                out = "error: %s" % e
            calls_made.append({"name": name, "arguments": f.get("arguments"), "result": out[:2000]})
            if show:
                say("[tool] %s(%s) -> %s" % (name, f.get("arguments"), out[:200]))
            msgs.append({"role": "tool", "tool_call_id": tc.get("id"), "content": out})
    else:
        raise Error("the model kept calling tools for %d rounds; stopped" % max_tool_rounds)
    return Reply(m.get("content") or "", message=m, usage=usage, model=r["model"], charged_usd=round(spent, 6), messages=msgs,
                 tool_calls=calls_made)


async def achat(messages, **kw):
    """chat() without blocking the event loop (runs in a thread). Streaming output still shows."""
    return await _to_thread(chat, messages, **kw)


class Chat:
    """A conversation that keeps its history.

        c = lpc.Chat(system="You are brief.")
        c.send("Hi")                 # streams, returns a Reply
        c.send("What is in this?", images=["cat.png"])
        c.history                    # the messages so far
    """

    def __init__(self, model=None, system=None, tools=None, **opts):
        self.model, self.tools, self.opts = model, tools, opts
        self.history = [{"role": "system", "content": system}] if system else []
        self.spent_usd = 0.0

    def send(self, text, images=None, files=None, stream=True, **kw):
        msgs = self.history + [{"role": "user", "content": text}]
        r = chat(msgs, model=kw.pop("model", None) or self.model, stream=stream, images=images, files=files, tools=self.tools,
                 **dict(self.opts, **kw))
        self.history = r.messages
        self.spent_usd += r.charged_usd or 0
        return r

    async def asend(self, text, **kw):
        return await _to_thread(self.send, text, **kw)

    def reset(self):
        self.history = [m for m in self.history if m.get("role") == "system"]

    def __repr__(self):
        n = sum(1 for m in self.history if m.get("role") == "user")
        return "<Chat: %d question%s, model %s>" % (n, "" if n == 1 else "s", self.model or STATE["chat_model"] or "auto")


# ------------------------------------------------------------------ pictures
class Image:
    """A made picture. Shows inline in Jupyter. .save(path), .bytes, .pil(), .url, .model, .prompt, .charged_usd."""

    def __init__(self, data, prompt="", model=None, url=None, charged_usd=None, revised_prompt=None):
        self.bytes, self.prompt, self.model, self.url = data, prompt, model, url
        self.charged_usd, self.revised_prompt = charged_usd, revised_prompt

    @property
    def mime(self):
        from lp import aiapi
        return aiapi.sniff(self.bytes or b"") or "image/png"

    def save(self, path=None):
        """Write the picture to path (default: a name from the prompt, in this folder). Returns the path."""
        ext = {"image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(self.mime, ".png")
        if not path:
            import re
            path = (re.sub(r"[^a-z0-9]+", "-", (self.prompt or "image").lower()).strip("-")[:40] or "image") + ext
        elif os.path.isdir(path):
            path = os.path.join(path, "image" + ext)
        with open(path, "wb") as f:
            f.write(self.bytes)
        return path

    def pil(self):
        import io
        from PIL import Image as P
        return P.open(io.BytesIO(self.bytes))

    def _lp_image_part(self):            # an Image can go straight back into chat(images=[...])
        from lp import aiapi
        return aiapi.image_part(self.bytes)

    def _repr_png_(self):
        return self.bytes if self.mime == "image/png" else None

    def _repr_jpeg_(self):
        return self.bytes if self.mime == "image/jpeg" else None

    def _repr_html_(self):
        if self.mime in ("image/png", "image/jpeg"):
            return None
        return "<img src='data:%s;base64,%s' style='max-width:100%%'/>" % (self.mime, base64.b64encode(self.bytes).decode())

    def __repr__(self):
        return "<Image %s, %d KB, %s%s>" % (self.mime, len(self.bytes or b"") // 1024, self.model,
                                             ", $%.4f" % self.charged_usd if self.charged_usd is not None else "")


def _image_price(model, size, n):
    return Info(lp_call(_api().media_price, "image", model or STATE["image_model"], size, None, n))


def image(prompt, model=None, size=None, ref=None, dry_run=False):
    """Make one picture. model: an id from lpc.models("image") (default: the cheapest you can use). size: a resolution the model
    lists, e.g. "1K". ref: a picture to start from. dry_run=True: only the price. Returns an Image (shows inline in Jupyter)."""
    if dry_run:
        return _image_price(model, size, 1)
    a = _api()
    r = lp_call(a.image, prompt, model=model or STATE["image_model"], size=size, ref=ref)
    data = base64.b64decode(r["b64_json"]) if r.get("b64_json") else lp_call(a.fetch, r["url"])
    return Image(data, prompt, r["model"], r.get("url"), r.get("charged_usd"), r.get("revised_prompt"))


async def aimage(prompt, **kw):
    return await _to_thread(image, prompt, **kw)


class ImageGrid(list):
    """Several Images; shows as a grid in Jupyter. .save(folder) writes them all."""

    def save(self, folder="."):
        os.makedirs(folder, exist_ok=True)
        import re
        ext = {"image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
        return [im.save(os.path.join(folder, "%02d-%s%s" % (i + 1, re.sub(r"[^a-z0-9]+", "-", (im.prompt or "image").lower()).strip("-")[:30] or "image",
                                                             ext.get(im.mime, ".png")))) for i, im in enumerate(self)]

    @property
    def charged_usd(self):
        return round(sum(im.charged_usd or 0 for im in self), 6)

    def _repr_html_(self):
        import html
        cells = "".join("<figure style='margin:4px'><img src='data:%s;base64,%s' style='width:100%%'/><figcaption style='font-size:12px'>%s</figcaption></figure>"
                        % (im.mime, base64.b64encode(im.bytes).decode(), html.escape(im.prompt[:80])) for im in self)
        return "<div style='display:grid;grid-template-columns:repeat(%d,1fr);gap:6px'>%s</div>" % (min(len(self), 3) or 1, cells)


def images(prompts, model=None, size=None, dry_run=False, workers=3):
    """Many pictures, a few at a time. dry_run=True returns the total price for all of them first.
    Returns an ImageGrid (a list of Image) in the order of prompts."""
    prompts = list(prompts)
    if dry_run:
        return _image_price(model, size, len(prompts))
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max(1, min(workers, len(prompts)))) as ex:
        return ImageGrid(ex.map(lambda p: image(p, model=model, size=size), prompts))


# ------------------------------------------------------------------ video
class Video:
    """A made video. Shows inline in Jupyter (a player). .save(path), .bytes, .id, .model, .prompt, .charged_usd."""

    def __init__(self, data, prompt="", model=None, id=None, charged_usd=None):
        self.bytes, self.prompt, self.model, self.id, self.charged_usd = data, prompt, model, id, charged_usd

    def save(self, path=None):
        path = path or "video-%s.mp4" % (self.id or "out")
        with open(path, "wb") as f:
            f.write(self.bytes)
        return path

    def _repr_html_(self):
        return "<video controls loop style='max-width:100%%' src='data:video/mp4;base64,%s'></video>" % base64.b64encode(self.bytes).decode()

    def __repr__(self):
        return "<Video %s, %d KB, %s%s>" % (self.id, len(self.bytes or b"") // 1024, self.model,
                                             ", $%.4f" % self.charged_usd if self.charged_usd is not None else "")


class _Bar:
    def __init__(self, total=100, label="video"):
        self.nb, self.w, self.label = notebook(), None, label
        if self.nb:
            try:
                import ipywidgets as W
                from IPython.display import display
                self.w = W.IntProgress(value=0, min=0, max=total, description=label)
                self.t = W.Label("queued")
                display(W.HBox([self.w, self.t]))
            except ImportError:
                self.nb = False

    def update(self, pct, text):
        if self.w is not None:
            self.w.value = int(pct)
            self.t.value = text
        else:
            sys.stdout.write("\r%s: [%-20s] %3d%% %s   " % (self.label, "#" * int(pct / 5), pct, text))
            sys.stdout.flush()

    def end(self, text):
        self.update(100, text)
        if self.w is None:
            sys.stdout.write("\n")


def video(prompt, seconds=None, model=None, resolution=None, ratio=None, first_image=None, dry_run=False, poll=5, timeout=900):
    """Make a short video. Starts it, shows a progress bar while it is made, and returns a Video (a player in Jupyter).
    dry_run=True: only the price. first_image: a picture (path, URL, PIL) to start from."""
    a = _api()
    if dry_run:
        return Info(lp_call(a.media_price, "video", model or STATE["video_model"], resolution, seconds or 5, 1))
    job = lp_call(a.video_start, prompt, model=model or STATE["video_model"], seconds=seconds, resolution=resolution, ratio=ratio,
                  first_image=first_image)
    bar, t0, st = _Bar(), time.time(), job
    while not a.is_final(st):
        if time.time() - t0 > timeout:
            raise Error("the video is still being made (id %s); get it later with lpc.video_result(%r)" % (job["id"], job["id"]))
        time.sleep(0.05 if mocked() else poll)
        st = lp_call(a.video_state, job["id"])
        bar.update(st.get("progress") or min(95, int((time.time() - t0) / 2)), "%s, %d s" % (st.get("status"), time.time() - t0))
    if st.get("status") != "completed":
        raise Error("the video failed: %s" % ((st.get("error") or {}).get("message") if isinstance(st.get("error"), dict) else st.get("error") or st.get("status")))
    bar.end("done in %d s" % (time.time() - t0))
    return Video(lp_call(a.video_content, job["id"]), prompt, job.get("model"), job["id"], job.get("charged_usd"))


def video_result(id):
    """A video started earlier (by id), when it is done."""
    a = _api()
    st = lp_call(a.video_state, id)
    if st.get("status") != "completed":
        raise Error("video %s is %s" % (id, st.get("status")))
    return Video(lp_call(a.video_content, id), "", st.get("model"), id)


async def avideo(prompt, **kw):
    return await _to_thread(video, prompt, **kw)
