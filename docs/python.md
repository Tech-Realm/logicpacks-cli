# LogicPacks for Python

`pip install logicpacks` gives you the `lp` command and the Python SDK in the same package.

```python
import logicpacks as lpc

lpc.login()                     # see "Signing in" below
lpc.chat("Explain LoRA in two lines")                    # streams; the default model is Smarter, else one your account can use
lpc.chat("What is in this picture?", images=["cat.png"])
img = lpc.image("a lighthouse at dawn", size="smallest") # shows inline in Jupyter; img.save("lighthouse.png")
vid = lpc.video("waves on a beach", seconds=2)          # a progress bar, then a player
lpc.credits()
```

`import logicpacks` takes well under a millisecond: every part is loaded the first time you use it.

## Signing in

`lpc.login()` uses, in this order: `lpc.login(api_key=...)`, the `LOGICPACKS_API_KEY` environment variable, the workspace's own key
(inside a LogicPacks workspace), and the key `lp login` saved on this computer. With none of them it starts the browser sign-in:
it prints a link and a code. In Jupyter the cell returns at once and the sign-in finishes in the background when you click Allow
(`lpc.login().wait()` blocks if you want). Nothing ever waits for typed input. `lpc.whoami()` says who you are signed in as.

## Models and chat

```python
lpc.models()                      # a list of dicts: pandas.DataFrame(lpc.models()) or lpc.models().df()
lpc.models("image")               # "chat", "image", "video", "embedding"
lpc.use_model(chat="default")     # the default for this session; labels ("Smarter", "Default") or ids

r = lpc.chat([{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}], model="smarter")
r.usage, r.charged_usd, r.model   # the answer is a str with these extras

c = lpc.Chat(system="You are brief.")   # a conversation that keeps its history
c.send("Hi"); c.send("And then?"); c.history
```

Pictures and files go with `images=[...]` (paths, URLs, bytes, PIL images) and `files=[...]` (PDF needs `pip install pypdf`,
or any text file). `lpc.user("Compare these", "a.png", "b.png")` builds one message by hand.

**Tools**: pass Python functions. Their type hints and docstrings become the tool schema; the model calls them, they run on your
computer, and the results go back until it answers. `r.tool_calls` lists what ran.

```python
def get_weather(city: str) -> dict:
    """The weather now in a city."""
    ...
lpc.chat("Weather in Lisbon?", tools=[get_weather])
```

Async: `await lpc.achat(...)`, `lpc.aimage`, `lpc.avideo`, `Chat.asend`.

## Prices before you spend

Every call that uses credits takes `dry_run=True` and then only returns the price: `lpc.chat(..., dry_run=True)`,
`lpc.image(..., dry_run=True)`, `lpc.images([...], dry_run=True)` (the whole batch), `lpc.video(..., dry_run=True)`,
`lpc.gpu.price(...)`, `lpc.gpu.job(...)` without `confirm=True`, `lpc.deploy(path, dry_run=True)`.

## Your own keys

```python
lpc.keys.providers()
lpc.keys.add_own("openai")    # asks with getpass: never echoed, never stored in the notebook
lpc.keys.ls()                 # masked: only the last four characters
lpc.keys.rm("openai")
lpc.keys.test()                         # one free call to the provider with your key
lpc.keys.pays("own")                    # who pays: "own" or "credits"
lpc.keys.model("gpt-5.1")               # the model your key answers with (kind="media", video=True for media)
lpc.keys.per_model("my-ws", ["gpt-5.1"]); lpc.keys.workspace("my-ws", on=False)
```

Your own key opens more chat models (and picture and video models for media providers); calls on them use your provider account,
not LogicPacks credits. `lpc.models()` marks them `own key: <provider>`.

## GPUs

```python
lpc.gpu.prices()
lpc.gpu.price("RTX 3060", minutes=5)
g = lpc.gpu.launch("RTX 3060", minutes=5, max_credits=2, confirm=True)
try:
    lpc.gpu.exec("nvidia-smi")
    lpc.gpu.get("out")
finally:
    lpc.gpu.stop()
```

Without `confirm=True` a launch only shows the price. Whole jobs (upload, run, results back, stop) with ready-made tools:

```python
job = lpc.gpu.job("bash blender.sh scene.py 1 3", gpu="RTX 3090", tools="blender", up=["blender.sh", "scene.py"],
                  expect=["frames/*.png"], max_credits=8, confirm=True)
job.wait(); job.files(); job.stop()
```

In a notebook, `%load_ext logicpacks.gpu` and `%%gpu` run a cell on the GPU.

## Workspaces, deploys, spaces

```python
lpc.workspace.ls()
r = lpc.workspace.exec("python -V"); r.stdout, r.stderr, r.code
lpc.workspace.cp("data.csv", "work:~/")
lpc.workspace.shell()          # a small terminal in Jupyter; elsewhere the `lp ssh` command

d = lpc.deploy("myapp/")       # the same as `lp deploy`; build lines stream in the notebook
d.url
lpc.deploy.logs(d.app, follow=True); lpc.deploy.rollback(d.app); lpc.deploy.delete(d.app, yes=True)
lpc.deploy.env.set(d.app, API_TOKEN="..."); lpc.deploy.env.ls(d.app)   # names only

lpc.spaces.search("pdf")
```

## Sharing and zones

```python
inv = lpc.zones.share("@ana", preset="sandboxed", project=8140)   # no preset: a viewer
inv["invite"]["link"]
lpc.zones.ls()                                       # each person's preset and zones
lpc.zones.set(inv["invite"]["id"], zones={"deploy": "none", "gpu": False})
lpc.zones.presets(); lpc.zones.preset_save("mine", {"terminal": "sandboxed"}); lpc.zones.unshare(inv["invite"]["id"])
lpc.access.codes(); lpc.access.new_invite(); lpc.access.redeem("LP-XXXX-XXXX")
```

The yolo preset (everything, the owner's own shell) needs `yes=True`.

## Mock mode

`LOGICPACKS_MOCK=1` (or `lpc.mock(True)`) answers every call from a stand-in on your computer: no account, no network, nothing
charged. The example notebooks run like this in CI. Every mock answer says "mock".

## Example notebooks

`lpc.examples.ls()` lists them and `lpc.examples.copy()` copies them into `./logicpacks-examples`: quickstart, a chatbot with
ipywidgets, your own keys, a GPU, pictures and files, a batch of pictures, tools, a deploy, and GPU jobs with ComfyUI, Blender,
a fine-tune with checkpoints and resume, and a Gaussian splat.
