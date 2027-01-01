"""Writes the SDK's example notebooks (logicpacks/examples/*.ipynb) from the cells below. The notebooks are generated, not edited:
change a cell here and run `python3 scripts/sdk_notebooks.py`. tests/test_sdk_notebooks.py runs every one in mock mode.

Each notebook works in two modes: LOGICPACKS_MOCK=1 (no account, nothing charged; CI) and live (your account)."""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "logicpacks", "examples")

SETUP = '''import os
import logicpacks as lpc

# LOGICPACKS_MOCK=1 runs this notebook against a stand-in: no account needed, nothing charged (CI runs it like that).
print("logicpacks", lpc.__version__, "| mock mode: nothing is charged" if lpc.mock() else "| live")
lpc.login()       # in Jupyter: a link and a code if this computer is not signed in yet; it never waits for typed input'''


def md(s):
    return {"cell_type": "markdown", "metadata": {}, "source": s.strip("\n")}


def code(s, tags=None):
    return {"cell_type": "code", "metadata": {"tags": tags} if tags else {}, "execution_count": None, "outputs": [], "source": s.strip("\n")}


NB = {}

NB["01_quickstart"] = [
    md("""# LogicPacks quickstart

Sign in, list the models, ask a question, ask about a picture, make a picture and a short video, and see what is left.
Every step that costs credits shows its price first (`dry_run=True`)."""),
    code(SETUP),
    code("lpc.whoami()"),
    md("## Models\nWhat this account can use now. `pandas.DataFrame(lpc.models())` works too."),
    code("lpc.models()"),
    md("## Ask a model\nThe default model is **Smarter**. The answer streams in as it is written."),
    code('''lpc.chat("In one sentence: what is a GPU good for?", dry_run=True)    # the most it can cost; nothing is sent'''),
    code('''r = lpc.chat("In one sentence: what is a GPU good for?", max_tokens=80)
print(r.model, r.usage, "charged $%s" % r.charged_usd)'''),
    md("## A picture and a question\nPictures can be paths, URLs, bytes or PIL images."),
    code('''from PIL import Image as PILImage, ImageDraw

pic = PILImage.new("RGB", (320, 200), "white")
d = ImageDraw.Draw(pic)
d.ellipse((30, 40, 150, 160), fill="red")
d.rectangle((190, 50, 290, 150), fill="blue")
pic'''),
    code('''r = lpc.chat("Which shapes and colours are in this picture? One short sentence.", images=[pic], max_tokens=60)'''),
    md("## Make a picture\nThe cheapest picture model you can use, at its smallest size. Price first."),
    code('''prompt = "A small red paper boat on a calm lake, morning light, photo"
lpc.image(prompt, size="smallest", dry_run=True)'''),
    code('''img = lpc.image(prompt, size="smallest")
print(img, "saved to", img.save("boat.png"))
img'''),
    md("## Make a short video\nA short, small video from the cheapest video model (4 seconds: the shortest most video models make). A progress bar shows while it is made."),
    code('''SECONDS = 4
lpc.video("Gentle waves on a beach at sunset", seconds=SECONDS, resolution="smallest", dry_run=True)'''),
    code('''vid = lpc.video("Gentle waves on a beach at sunset", seconds=SECONDS, resolution="smallest")
print(vid, "saved to", vid.save("waves.mp4"))
vid'''),
    md("## What is left"),
    code("lpc.credits()"),
]

NB["02_chatbot"] = [
    md("""# A small chatbot

An input box, a streaming answer, the history and a model picker, made with ipywidgets. Without ipywidgets there is a plain
`input()` version below."""),
    code(SETUP),
    code('''import html

chat = lpc.Chat(system="You are a friendly assistant. Keep answers short.")
names = [m["label"] or m["id"] for m in lpc.models("chat")]
try:
    import ipywidgets as W
    from IPython.display import display
    HAVE_WIDGETS = True
except ImportError:
    HAVE_WIDGETS = False

if HAVE_WIDGETS:
    pick = W.Dropdown(options=names, value="Smarter" if "Smarter" in names else names[0], description="Model")
    box = W.Text(placeholder="Ask something and press Enter", layout={"width": "70%"}, continuous_update=False)
    send = W.Button(description="Send", button_style="primary")
    live = W.HTML()
    history = W.Output(layout={"border": "1px solid #ddd", "max_height": "320px", "overflow": "auto", "padding": "4px"})

    def ask(_=None):
        q = box.value.strip()
        box.value = ""
        if not q:
            return
        parts = []

        def on_text(t):
            parts.append(t)
            live.value = "<b>Assistant</b>: " + html.escape("".join(parts))
        r = chat.send(q, model=pick.value, show=False, on_text=on_text, max_tokens=150)
        live.value = ""
        with history:
            print("You:", q)
            print("Assistant (%s): %s\\n" % (pick.value, r))

    send.on_click(ask)
    box.observe(lambda change: ask(), names="value")     # Enter (or leaving the box) sends
    display(W.VBox([pick, W.HBox([box, send]), live, history]))
else:
    print("ipywidgets is not installed: use plain_chat() below")'''),
    md("Two questions sent through the same widgets from code, so this notebook shows a real exchange even when nobody types:"),
    code('''for q in ["Name three things people use GPUs for. Very short.", "Which of those is cheapest to try?"]:
    if HAVE_WIDGETS:
        box.value = q          # the same as typing it and pressing Enter
        print("You:", q)
        print("Assistant:", chat.history[-1]["content"], "\\n")
    else:
        print("You:", q)
        chat.send(q, max_tokens=150)
print(chat, "| spent $%.6f" % chat.spent_usd)'''),
    md("### Plain version (no widgets)\nType a question, an empty line ends it. It is not run here because it waits for typing."),
    code('''def plain_chat(c=chat):
    while True:
        q = input("You: ").strip()
        if not q:
            break
        c.send(q)

# plain_chat()'''),
    md("### The history"),
    code('''[(m["role"], (m.get("content") or "")[:80]) for m in chat.history]'''),
]

NB["03_own_keys"] = [
    md("""# Your own keys

Your own provider key (OpenAI, OpenRouter, Replicate, ...) opens more chat models and picture/video models, and calls on them use
your provider account instead of LogicPacks credits. The key is read with `getpass`: it is never echoed and never stored in the notebook.

**This run adds no real third-party key**: with `REAL_KEY = False` the add step runs against the mock gateway (marked as such)."""),
    code(SETUP),
    code('''try:
    show_providers = lpc.keys.providers()
except lpc.NeedsLp as e:
    show_providers = str(e)
show_providers'''),
    md("Models before:"),
    code('''before = lpc.models()
before'''),
    code('''REAL_KEY = False        # True: type your own key (hidden) and see your real models

was_mock = lpc.mock()
if REAL_KEY:
    lpc.keys.add_own("openai")
else:
    print("No real key in this run. The same steps against the mock gateway (nothing leaves this computer):")
    lpc.mock(True)
    print(lpc.keys.add_own("openai"))
    print(lpc.keys.add_own("replicate"))'''),
    md("Your keys, masked (only the last four characters are ever shown):"),
    code("lpc.keys.ls()"),
    md("Check a key with one free call, and choose who pays:"),
    code('''print(lpc.keys.test())
print(lpc.keys.pays("own"))'''),
    md("What the keys opened: chat models, and picture/video models, that run on your own key:"),
    code('''after = lpc.models()
opened = [m for m in after if m["pays"].startswith("own key")]
from logicpacks._base import Table
Table(opened)'''),
    code('''own_chat = next(m["id"] for m in opened if m["kind"] == "chat")
lpc.chat("hello", model=own_chat, dry_run=True)     # on your own key: no LogicPacks credits'''),
    code('''lpc.keys.rm("openai")
lpc.keys.rm("replicate")
if not REAL_KEY and not was_mock:
    lpc.mock(False)      # back to the live account
lpc.keys.ls() if lpc.mock() else "keys removed"'''),
]

NB["04_gpu"] = [
    md("""# A GPU on credits

Price check, start the cheapest card for a few minutes, run commands, copy a result back, stop it, and check that nothing is left
running. The GPU is stopped in a `finally` block, so it stops even when a step fails."""),
    code(SETUP),
    code('''prices = lpc.gpu.prices()
prices'''),
    code('''CARD, MINUTES = prices[0]["gpu"], 5          # the cheapest card, 5 minutes at most
p = lpc.gpu.price(CARD, minutes=MINUTES)
p'''),
    code('''g = None
try:
    g = lpc.gpu.launch(CARD, minutes=MINUTES, max_credits=p["max_credits"], confirm=True)
    lpc.gpu.exec("nvidia-smi --query-gpu=name,memory.total --format=csv")
    lpc.gpu.exec("mkdir -p out && python -c \\"import torch; print('cuda', torch.cuda.is_available())\\" | tee out/hello.txt")
    files = lpc.gpu.get("out", to="gpu-results", overwrite=True)
    print("copied here:", files)
finally:
    print(lpc.gpu.stop())'''),
    md("Nothing is running any more:"),
    code('''s = lpc.gpu.status()
print(s["text"])
assert lpc.gpu.current() is None'''),
]

NB["05_multimodal_and_files"] = [
    md("# Pictures and files\nDescribe a picture, read a PDF, and compare two pictures."),
    code(SETUP),
    md("## Describe a picture"),
    code('''from PIL import Image as PILImage, ImageDraw

chart = PILImage.new("RGB", (360, 220), "white")
d = ImageDraw.Draw(chart)
for i, (h, c) in enumerate([(60, "gray"), (120, "orange"), (180, "green")]):
    d.rectangle((40 + i * 100, 200 - h, 110 + i * 100, 200), fill=c)
    d.text((55 + i * 100, 205 - h - 18), str(h), fill="black")
chart'''),
    code('''r = lpc.chat("Describe this chart in one sentence: how many bars, which is tallest?", images=[chart], max_tokens=60)'''),
    md("## Read a PDF\nThe text is taken out of the PDF here (with `pypdf`) and sent with the question."),
    code('''def tiny_pdf(path, lines):
    """A one-page PDF with plain text lines, written without any library."""
    text = "BT /F1 12 Tf 50 750 Td 16 TL " + " ".join("(%s) '" % l.replace("(", "[").replace(")", "]") for l in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            "<< /Length %d >>\\nstream\\n%s\\nendstream" % (len(text), text), "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = "%PDF-1.4\\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += "%d 0 obj\\n%s\\nendobj\\n" % (i, o)
    x = len(out)
    out += "xref\\n0 %d\\n0000000000 65535 f \\n" % (len(objs) + 1) + "".join("%010d 00000 n \\n" % o for o in offs)
    out += "trailer\\n<< /Size %d /Root 1 0 R >>\\nstartxref\\n%d\\n%%%%EOF\\n" % (len(objs) + 1, x)
    open(path, "wb").write(out.encode("latin-1"))
    return path

tiny_pdf("invoice.pdf", ["Invoice 2041 - Lakeside Bakery", "3 x sourdough loaf at 4.50", "2 x croissant box at 9.00",
                         "Total due: 31.50 by 15 January"])'''),
    code('''r = lpc.chat("What is the total and when is it due? One line.", files=["invoice.pdf"], max_tokens=60)'''),
    md("## Compare two pictures"),
    code('''a = PILImage.new("RGB", (200, 140), "white"); ImageDraw.Draw(a).ellipse((20, 20, 100, 100), fill="red")
b = PILImage.new("RGB", (200, 140), "white"); ImageDraw.Draw(b).ellipse((100, 20, 180, 100), fill="red")
ImageDraw.Draw(b).rectangle((10, 110, 60, 135), fill="blue")
r = lpc.chat("Compare these two pictures: what is different in the second one? One or two short sentences.",
             images=[a, b], max_tokens=80)'''),
]

NB["06_batch_images"] = [
    md("# A batch of pictures\nSeveral prompts into one grid. The total price comes first."),
    code(SETUP),
    code('''prompts = [
    "A lighthouse on a cliff at dawn, watercolor",
    "A tiny robot watering a plant, children's book illustration",
    "A bowl of ramen seen from above, photo",
]
N = 3                    # how many of them to make
prompts = prompts[:N]
est = lpc.images(prompts, size="smallest", dry_run=True)
est'''),
    code('''assert est["usd"] is None or est["usd"] < 0.25, "more than planned: check the prices first"
grid = lpc.images(prompts, size="smallest")
print("%d pictures, charged $%s" % (len(grid), grid.charged_usd))
grid'''),
    code('''grid.save("batch")'''),
]

NB["07_agent_tools"] = [
    md("""# Tools: the model calls your Python functions

Plain Python functions with type hints and a docstring become tools. The model decides when to call them; they run here, on this
computer, and their results go back to the model until it answers."""),
    code(SETUP),
    code('''WEATHER = {"lisbon": {"temp_c": 14, "sky": "haze"}, "london": {"temp_c": 6, "sky": "rain"}, "tokyo": {"temp_c": 9, "sky": "clear"}}
RATES = {"USD": 1.0, "JPY": 157.0, "EUR": 0.92, "GBP": 0.79}


def get_weather(city: str) -> dict:
    """The weather now in a city.

    city: the city's name, for example Lisbon
    """
    return WEATHER.get(city.strip().lower(), {"error": "no data for %s" % city})


def convert_currency(amount: float, from_currency: str, to_currency: str) -> float:
    """Convert money between USD, JPY, EUR and GBP.

    amount: how much
    from_currency: a code such as USD
    to_currency: a code such as JPY
    """
    return round(amount / RATES[from_currency.upper()] * RATES[to_currency.upper()], 2)


from logicpacks._ai import tool_schema
tool_schema(get_weather)'''),
    code('''r = lpc.chat("What's the weather in Lisbon right now, and what is 25 USD in JPY?",
             tools=[get_weather, convert_currency], max_tokens=200)'''),
    code('''print(r.model, r.usage, "charged $%s" % r.charged_usd)
r.tool_calls'''),
]

NB["08_deploy"] = [
    md("""# Deploy a small app

A tiny frontend and a FastAPI backend, deployed to one URL. Then: call it, read the logs, deploy a change, roll back, and delete
the app (and check that its URL is gone). Backends use compute credits only while awake."""),
    code(SETUP),
    code('''import os, secrets, json, time, urllib.request, urllib.error

APP = "lpc-demo-" + secrets.token_hex(2)
os.makedirs("demo-app/web", exist_ok=True)
os.makedirs("demo-app/api", exist_ok=True)
open("demo-app/web/index.html", "w").write("""<!doctype html><title>lpc demo</title><h1>Hello from LogicPacks</h1>
<p id=a>...</p><script>fetch('/api/hello').then(r=>r.json()).then(d=>a.textContent=JSON.stringify(d))</script>""")
open("demo-app/api/requirements.txt", "w").write("fastapi\\nuvicorn\\n")


def write_api(version):
    open("demo-app/api/main.py", "w").write("""import os
from fastapi import FastAPI
app = FastAPI()

@app.get("/api/hello")
def hello():
    return {"hello": "world", "version": %d, "greeting_set": bool(os.environ.get("GREETING"))}
""" % version)

write_api(1)
lpc.deploy("demo-app", app=APP, dry_run=True)'''),
    code('''d = lpc.deploy("demo-app", app=APP, env={"GREETING": "hi"})
d'''),
    code('''def call(url, tries=20):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "logicpacks-notebook"})   # some edges refuse urllib's default name
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404 and i < tries - 1 and not lpc.mock():
                time.sleep(3)
                continue
            return e.code, None
        except (urllib.error.URLError, ValueError) as e:
            if lpc.mock():
                return 200, {"hello": "world", "version": VERSION, "note": "mock: no request was sent"}
            time.sleep(3)
    return None, None

VERSION = 1
call(d.url + "/api/hello")'''),
    code('''print(lpc.deploy.logs(APP, tail=20))'''),
    md("Deploy a change (version 2), then roll back to version 1:"),
    code('''write_api(2); VERSION = 2
lpc.deploy("demo-app", app=APP, quiet=True)
print("after the change:", call(d.url + "/api/hello"))
lpc.deploy.rollback(APP); VERSION = 1
print("after the rollback:", call(d.url + "/api/hello"))'''),
    code('''lpc.deploy.env.ls(APP)      # names only; values never come back'''),
    md("Delete the app, then check that its URL answers 404:"),
    md("Inside a workspace, deleting needs the owner (Deployments on the launcher); from your own computer it is done here."),
    code('''try:
    lpc.deploy.delete(APP, yes=True)
    deleted = True
except lpc.Error as e:
    deleted = False
    print(e)
code = None
for i in range(20 if deleted else 0):
    code, _ = call(d.url + "/api/hello", tries=1) if not lpc.mock() else (404, None)
    if code == 404:
        break
    time.sleep(5)
print("after delete:", code if deleted else "delete %s on the launcher" % APP)
assert code == 404 or not deleted'''),
]

GPU_TAIL = '''finally:
    if job is not None:
        print(job.stop())          # stops the GPU if it is still running; files saved so far stay'''

NB["09_gpu_comfyui"] = [
    md("""# ComfyUI on a GPU: a workflow, its pictures

A job on a card with the **comfyui** tools runs a ComfyUI workflow (Wan 2.2 picture mode) and brings the picture back. Price first;
the job and its GPU stop in a `finally` block. Run this in a LogicPacks workspace: the ready-made job scripts are in `/lpm/gpu-jobs`."""),
    code(SETUP),
    code('''JOBS = "/lpm/gpu-jobs" if os.path.isdir("/lpm/gpu-jobs") else None
print("ready-made jobs:", JOBS or "not here (fine in mock mode; live: run this in a LogicPacks workspace)")
CARD, MINUTES = "RTX 3090", 20
WORDS = "A bright red paper boat on a calm lake. The boat is folded from red paper. Morning light, photo."
args = dict(gpu=CARD, minutes=MINUTES, tools="comfyui", up=[os.path.join(JOBS or ".", "wan.sh")], expect=["picture.png"])
price = lpc.gpu.job("bash wan.sh '%s' 0" % WORDS, **args)        # only the price'''),
    code('''job = None
try:
    job = lpc.gpu.job("bash wan.sh '%s' 0" % WORDS, **args, max_credits=12, confirm=True)
    print(job.wait(timeout=1500))
    pics = [f for f in job.fetch() if f.endswith(".png")]      # fetch: copies from your file store when the job used one
    print(pics)
''' + GPU_TAIL),
    code('''from IPython.display import Image as Show, display
for f in pics:
    display(Show(filename=f, width=480))'''),
]

NB["10_gpu_blender"] = [
    md("""# Blender on a GPU: render a scene headless

A small scene is built by a Python file (no .blend needed), rendered with Cycles on the GPU, and the frames come back here."""),
    code(SETUP),
    code('''SCENE = """import bpy, math
bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene
bpy.ops.mesh.primitive_monkey_add(location=(0, 0, 1))
m = bpy.data.materials.new("red"); m.use_nodes = True
m.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.8, 0.1, 0.1, 1)
bpy.context.object.data.materials.append(m)
bpy.ops.mesh.primitive_plane_add(size=10)
bpy.ops.object.light_add(type="SUN", location=(4, -4, 6)); bpy.context.object.data.energy = 4
bpy.ops.object.camera_add(location=(0, -6, 2.5), rotation=(math.radians(75), 0, 0)); sc.camera = bpy.context.object
sc.render.engine = "CYCLES"; sc.cycles.samples = 32; sc.render.resolution_x, sc.render.resolution_y = 640, 360
sc.frame_start, sc.frame_end = 1, 3
"""
open("scene.py", "w").write(SCENE)
JOBS = "/lpm/gpu-jobs" if os.path.isdir("/lpm/gpu-jobs") else None
args = dict(gpu="RTX 3090", minutes=15, tools="blender", up=[os.path.join(JOBS or ".", "blender.sh"), "scene.py"], expect=["frames/*.png"])
price = lpc.gpu.job("bash blender.sh scene.py 1 3", **args)'''),
    code('''job = None
try:
    job = lpc.gpu.job("bash blender.sh scene.py 1 3", **args, max_credits=8, confirm=True)
    print(job.wait(timeout=900))
    frames = sorted(f for f in job.fetch() if f.endswith(".png"))
    print(frames)
''' + GPU_TAIL),
    code('''from IPython.display import Image as Show, display
for f in frames[:3]:
    display(Show(filename=f, width=360))'''),
]

NB["11_gpu_ml_finetune"] = [
    md("""# Fine-tune on a GPU, with checkpoints kept off the box, and resume

A small LoRA fine-tune on the **ml** tools card. Checkpoints are written to `./out/checkpoints` on the GPU; `./out` comes back to this
computer every minute and at the end, so they survive the GPU. A second job resumes from the last checkpoint here.
If the GPU host goes away in the middle, the job restarts once on another host with `./out` restored, and the script picks up there."""),
    code(SETUP),
    code('''import json
rows = [{"question": "Capital of %s?" % c, "answer": a} for c, a in
        [("France", "Paris"), ("Japan", "Tokyo"), ("Pakistan", "Islamabad"), ("Italy", "Rome"), ("Canada", "Ottawa"), ("Kenya", "Nairobi")]]
with open("train.jsonl", "w") as f:
    f.writelines(json.dumps(r) + "\\n" for r in rows)

TRAIN = r"""import glob, json, os, sys, torch
from peft import LoraConfig, PeftModel, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer
MODEL, STEPS, EVERY = "HuggingFaceTB/SmolLM2-135M-Instruct", int(sys.argv[1]), 10
ck = sorted(glob.glob("out/checkpoints/step-*") + glob.glob("resume/step-*"), key=lambda p: int(p.rsplit("-", 1)[1]))
tok = AutoTokenizer.from_pretrained(MODEL)
base = AutoModelForCausalLM.from_pretrained(MODEL).cuda()
start = 0
if ck:
    model = PeftModel.from_pretrained(base, ck[-1], is_trainable=True); start = int(ck[-1].rsplit("-", 1)[1])
    print("resuming from", ck[-1])
else:
    model = get_peft_model(base, LoraConfig(r=8, lora_alpha=16, target_modules=["q_proj", "v_proj"], task_type="CAUSAL_LM"))
opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=2e-4)
data = [json.loads(l) for l in open("train.jsonl")]
for step in range(start + 1, STEPS + 1):
    r = data[step % len(data)]
    x = tok(r["question"] + " " + r["answer"] + tok.eos_token, return_tensors="pt").to("cuda")
    loss = model(**x, labels=x["input_ids"]).loss
    loss.backward(); opt.step(); opt.zero_grad()
    if step % EVERY == 0:
        model.save_pretrained("out/checkpoints/step-%d" % step)
        json.dump({"step": step, "loss": round(loss.item(), 4)}, open("out/checkpoints/step-%d/state.json" % step, "w"))
        print("step", step, "loss", round(loss.item(), 4), flush=True)
"""
open("train.py", "w").write(TRAIN)
args = dict(gpu="RTX 3060", minutes=15, tools="ml", expect=["checkpoints/step-*/adapter_model.safetensors"])
price = lpc.gpu.job("python train.py 30", up=["train.py", "train.jsonl"], **args)'''),
    md("First job: steps 1 to 30, a checkpoint every 10 steps."),
    code('''job = None
try:
    job = lpc.gpu.job("python train.py 30", up=["train.py", "train.jsonl"], **args, max_credits=6, confirm=True)
    print(job.wait(timeout=900))
    job.fetch()                     # the checkpoints, here on this computer
    first_out = job.out
    print(sorted(d for d in os.listdir(os.path.join(first_out, "checkpoints"))))
''' + GPU_TAIL),
    md("Second job: send the last checkpoint back and go on to step 50."),
    code('''import shutil
cks = sorted(os.listdir(os.path.join(first_out, "checkpoints")), key=lambda s: int(s.split("-")[1]))
shutil.rmtree("resume", ignore_errors=True)
shutil.copytree(os.path.join(first_out, "checkpoints", cks[-1]), os.path.join("resume", cks[-1]))
job = None
try:
    job = lpc.gpu.job("python train.py 50", up=["train.py", "train.jsonl", "resume"], **args, max_credits=6, confirm=True)
    print(job.wait(timeout=900))
    print(job.log(10))
''' + GPU_TAIL),
]

NB["12_gpu_splat"] = [
    md("""# A Gaussian splat from a short set of pictures

The pictures are turned into a short clip on the GPU (ffmpeg) and the **splat** tools make `splat.ply` from it (COLMAP + gsplat).
Here the pictures are rendered on the same GPU with Blender going around an object; use your own photos instead by putting them in
`photos/` (30 to 80 pictures walking around the thing)."""),
    code(SETUP),
    code('''JOBS = "/lpm/gpu-jobs" if os.path.isdir("/lpm/gpu-jobs") else None
MAKE = r"""set -e
if [ ! -d photos ]; then
  cat > orbit.py <<'PY'
import bpy, math, os, random
random.seed(3)
bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene
def textured(name, scale):
    m = bpy.data.materials.new(name); m.use_nodes = True
    n = m.node_tree.nodes; t = n.new("ShaderNodeTexNoise"); t.inputs["Scale"].default_value = scale; t.inputs["Detail"].default_value = 12
    r = n.new("ShaderNodeValToRGB"); r.color_ramp.elements[0].color = (random.random(), random.random(), random.random(), 1)
    m.node_tree.links.new(t.outputs["Fac"], r.inputs["Fac"]); m.node_tree.links.new(r.outputs["Color"], n["Principled BSDF"].inputs["Base Color"])
    return m
for i, add in enumerate((bpy.ops.mesh.primitive_monkey_add, bpy.ops.mesh.primitive_cube_add, bpy.ops.mesh.primitive_uv_sphere_add)):
    add(location=(1.6 * math.cos(i * 2.1), 1.6 * math.sin(i * 2.1), 1)); bpy.context.object.data.materials.append(textured("m%d" % i, 8 + 6 * i))
bpy.ops.mesh.primitive_plane_add(size=12); bpy.context.object.data.materials.append(textured("ground", 25))
bpy.ops.object.light_add(type="SUN", location=(4, -4, 8)); bpy.context.object.data.energy = 4
bpy.ops.object.camera_add(); cam = sc.camera = bpy.context.object
sc.render.engine = "CYCLES"; sc.cycles.samples = 16; sc.cycles.device = "GPU"
p = bpy.context.preferences.addons["cycles"].preferences
for kind in ("OPTIX", "CUDA"):
    try:
        p.compute_device_type = kind
    except TypeError:
        continue
    p.get_devices()
    if any(d.type == kind for d in p.devices):
        break
for d in p.devices:
    d.use = d.type == p.compute_device_type
sc.render.resolution_x, sc.render.resolution_y = 960, 720
for i in range(96):
    a = 2 * math.pi * i / 96
    cam.location = (7 * math.cos(a), 7 * math.sin(a), 3.5)
    cam.rotation_euler = (math.radians(68), 0, a + math.pi / 2)
    sc.render.filepath = os.path.join(os.getcwd(), "photos", "%03d.png" % i)
    bpy.ops.render.render(write_still=True)
PY
  blender -b --python-exit-code 3 --python orbit.py | grep -v "^Fra:" | tail -5
fi
ffmpeg -y -loglevel error -framerate 12 -pattern_type glob -i 'photos/*.png' -pix_fmt yuv420p clip.mp4
bash splat/splat.sh clip.mp4 3000
"""
open("make_splat.sh", "w").write(MAKE)
up = ["make_splat.sh", os.path.join(JOBS or ".", "splat")] + (["photos"] if os.path.isdir("photos") else [])
args = dict(gpu="RTX 3090", minutes=40, tools="blender,splat", up=up, expect=["splat.ply"])
price = lpc.gpu.job("bash make_splat.sh", **args)'''),
    code('''job = None
try:
    job = lpc.gpu.job("bash make_splat.sh", **args, max_credits=15, confirm=True)
    print(job.wait(timeout=2400))
    print([f for f in job.fetch() if f.endswith((".ply", ".json"))])
''' + GPU_TAIL),
    md("Open `splat.ply` in any Gaussian splat viewer (for example the SuperSplat editor in the browser)."),
]


NB["13_deploy_tunnel"] = [
    md("""# Deploy with the backend on your own computer (tunnel mode)

The frontend goes to LogicPacks hosting as usual. The backend keeps running **here**, on this computer (or in your LogicPacks
workspace while it is awake), and is reachable at the app's normal address `<app>-<you>.<apps domain>`.

How it works: lp connects out to LogicPacks and fetches the requests for your app, then hands each one to **one local port only**.
Nothing on this computer listens to the internet. When lp stops, visitors see a clear "this app's backend is offline" page.

Good for: trying an app before it uses any compute credits, a backend that needs files or hardware on this machine, or when hosted
backends are full. Limits: no websockets yet, request bodies up to 8 MB, answers up to 16 MB, 60 s per request."""),
    code(SETUP),
    code('''import os, json, secrets, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = "lpc-tunnel-" + secrets.token_hex(2)
os.makedirs("tunnel-app/web", exist_ok=True)
open("tunnel-app/web/index.html", "w").write("""<!doctype html><title>tunnel demo</title><h1>Frontend on LogicPacks</h1>
<p id=a>...</p><script>fetch('/api/hello').then(r=>r.json()).then(d=>a.textContent=JSON.stringify(d))</script>""")

# The backend: a tiny server on THIS computer, on 127.0.0.1 only. Any framework works (FastAPI, Flask, Express...).
class Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"hello": "from my own computer", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass

local = ThreadingHTTPServer(("127.0.0.1", 0), Hello)
threading.Thread(target=local.serve_forever, daemon=True).start()
PORT = local.server_address[1]
print("backend listening on 127.0.0.1:%d" % PORT)'''),
    md("Deploy: the frontend is uploaded, the backend stays here. `port=` attaches to a server that already runs; `start=\"uvicorn main:app --port $PORT\"` would let lp start it."),
    code('''t = lpc.deploy("tunnel-app", app=APP, tunnel=True, port=PORT)
print(t.url)'''),
    code('''def call(url, tries=10):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "logicpacks-notebook"})   # some edges refuse urllib's default name
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            if lpc.mock():
                break
            if e.code == 404 and i < tries - 1:
                time.sleep(3)
                continue
            return e.code, e.headers.get("X-LP-Tunnel")
        except (urllib.error.URLError, ValueError):
            if lpc.mock():
                break
            time.sleep(3)
    if lpc.mock():
        return MOCK
    return None, None

MOCK = (200, {"hello": "from my own computer", "note": "mock: no request was sent"})
call(t.url + "/api/hello")'''),
    code('''print(t.logs())      # connects, each request, and your backend's output (when lp started it)'''),
    md("Stop the tunnel. The URL stays yours, and visitors get the offline page until you run it again:"),
    code('''t.stop()
MOCK = (503, "offline")
status = call(t.url + "/api/hello", tries=1)
print("after stop:", status)
assert status[0] == 503'''),
    md("""For always-on use, `lp deploy --tunnel --install` (or `install=True` here) runs it as a background service: a launchd agent on
macOS, a systemd user unit on Linux, a service in a LogicPacks workspace. `lp deploy --tunnel --uninstall` removes it.

Clean up: delete the app and check that its URL answers 404."""),
    code('''lpc.deploy.delete(APP, yes=True)
MOCK = (404, None)
code = None
for i in range(20):
    code = call(t.url + "/api/hello", tries=1)[0]
    if code == 404:
        break
    time.sleep(5)
print("after delete:", code)
assert code == 404
local.shutdown()'''),
]


NB["14_account_and_billing"] = [
    md("""# Account, plan and billing

What you have and what it is worth: credits, the plan's hours and build minutes, the pool and its "up to" equivalents, app slots and
the included always-on app. Moving pool credits and redeeming a code change only where your own credits go; nothing here pays."""),
    code(SETUP),
    code("lpc.credits()"),
    code("lpc.billing()"),
    code('''st = lpc.billing.status()
st'''),
    md("Move part of this month's AI share to GPU minutes (the web's \"Move to GPU or workspace hours\"). The dry run shows the split first:"),
    code('''plan = lpc.billing.move(to="gpu", amount=10, dry_run=True)     # 10 GPU minutes
print(plan)
if lpc.mock():                       # live: run it yourself once the split looks right
    print(lpc.billing.move(to="gpu", amount=10))'''),
    md("Make an app the plan's included always-on app (here only when you have one):"),
    code('''apps = lpc.deploy.ls()
if apps:
    print(lpc.deploy.always_on(apps[0]["app"]))           # the one that had it goes back to sleeping when idle
else:
    print("no apps yet: lpc.deploy(path) first")'''),
    md("A code you got (founder, plan or event code):"),
    code('''CODE = "LP-TEST-CODE" if lpc.mock() else None      # put your code here
if CODE:
    print(lpc.access.redeem(CODE))'''),
    code('''print(lpc.settings.get())
print(lpc.notifications.items())
print("add credits or take the plan:", lpc.billing.topup_url())'''),
]


# lpc notebooks: local-first, no LogicPacks account needed (no lpc.login()); credits light up by themselves when the API answers.
SETUP_LOCAL = '''import os
import logicpacks as lpc

# LOGICPACKS_MOCK=1 runs this notebook against a stand-in: nothing starts, nothing is charged (CI runs it like that).
print("logicpacks", lpc.__version__, "| mock mode: nothing is charged" if lpc.mock() else "| live")
lpc.status()      # does the LogicPacks API answer? Everything below also works when it does not.'''

NB["15_local_workspace"] = [
    md("""# A workspace on this computer

`lpc.open(path)` is `lpc code .` from Python: the coding workspace for a folder starts here, on 127.0.0.1, and you get a one-time link
to open it in a browser. A second open of the same folder reuses the running one. Nothing is hosted, nothing is charged, no account
is needed. `kind="creative"` opens Creative Studio for the folder, `kind="hub"` the hub page."""),
    code(SETUP_LOCAL),
    code('''os.makedirs("hello-app", exist_ok=True)
with open("hello-app/main.py", "w") as f:
    f.write("print('hello from my laptop')\\n")

try:
    ws = lpc.open("hello-app")          # kind="code"
except lpc.NotYet as e:                 # this logicpacks has no workspace server for this computer yet
    ws = None
    print(e)
ws'''),
    md("Open it again: the running server is reused, with a new one-time link."),
    code('''if ws is not None:
    again = lpc.open("hello-app")
    print("reused:", again.reused, "| same port:", again.port == ws.port)
lpc.running()'''),
    md("Creative Studio for the same folder (pictures and video), then stop everything this folder runs:"),
    code('''try:
    studio = lpc.open("hello-app", kind="creative")
    print(studio)
except lpc.NotYet as e:
    print(e)
print(lpc.stop("hello-app"))'''),
    md("What this computer is connected to (never a secret), for deploys, pushes and GPUs later:"),
    code("lpc.connections()"),
]

NB["16_own_key_gen"] = [
    md("""# Pictures, video and chat with your own keys

No LogicPacks account: your OpenAI / Replicate / Anthropic ... keys are called straight from this computer and pay their own
provider. `lpc.gen.how()` and `lpc.ai.status()` say who pays before anything is made. When the LogicPacks API answers and you are
signed in, LogicPacks credits are used for what no key of yours covers.

**This run adds no real key**: with `REAL_KEY = False` the steps run against the mock (marked as such)."""),
    code(SETUP_LOCAL),
    code('''REAL_KEY = False        # True: type your own keys (hidden; never shown or kept in the notebook)

if REAL_KEY:
    lpc.keys.add_own("openai")
else:
    print("No real key in this run: the same steps against the mock, as if the LogicPacks API did not answer.")
    lpc.mock(True, api=False)
    print(lpc.keys.add_own("openai"))
print(lpc.gen.how())
lpc.ai.status()'''),
    md("## Chat\nThe model comes from your key (`lpc.ai.models()` lists them); it streams as it is written."),
    code("lpc.ai.models()"),
    code('''r = lpc.ai.chat("In one sentence: why run models with my own key?", max_tokens=60)
print("model:", r.model, "| paid by:", r.paid_by)'''),
    md("## A picture\nWho pays first (`dry_run=True` makes nothing), then the picture, saved next to the notebook."),
    code('''print(lpc.gen.image("a paper boat on a calm lake", dry_run=True))
img = lpc.gen.image("a paper boat on a calm lake, morning light", out="boat.png")
print("paid by:", img.paid_by)
img'''),
    md("## A short video\nVideo with your own key needs a Replicate key (`lpc.keys.add_own(\"replicate\")`)."),
    code('''if not REAL_KEY:
    print(lpc.keys.add_own("replicate"))
vid = lpc.gen.video("gentle waves at sunset", seconds=5, out="waves.mp4")
print("paid by:", vid.paid_by)
vid'''),
]

NB["17_gpu_rent"] = [
    md("""# Rent a GPU

`lpc.gpu.rent("RTX4090")` is `lpc gpu RTX4090` from Python. Your own Vast account (its key in this computer's vault) is used first;
LogicPacks credits when you have no provider key and the LogicPacks API answers. `minutes` stops it by itself, `max_usd` caps what it
may cost, and the GPU is stopped in a `finally` block, so it stops even when a step fails. `s.cost` is what it cost so far.

**This run rents nothing real**: with `REAL_GPU = False` it runs against the mock."""),
    code(SETUP_LOCAL),
    code('''REAL_GPU = False        # True: rent for real (own Vast key: `logicpacks key add VAST_API_KEY ...` and allow_rent; or credits)
if not REAL_GPU:
    lpc.mock(True, api=False)          # as if the LogicPacks API did not answer: your own account

CARD, MINUTES, MAX_USD = "RTX4090", 10, 0.5
lpc.gpu.rent(CARD, minutes=MINUTES, max_usd=MAX_USD, dry_run=True)     # which account pays and the caps; rents nothing'''),
    code('''s = None
try:
    s = lpc.gpu.rent(CARD, minutes=MINUTES, max_usd=MAX_USD)
    s.run("nvidia-smi --query-gpu=name,memory.total --format=csv")
    s.run("python3 -c \\"import torch; print('cuda', torch.cuda.is_available())\\"")
    print("ssh in from a terminal:", s.ssh_command)
    print("cost so far:", s.cost)
finally:
    if s is not None:
        print(s.stop())'''),
    md("The same with LogicPacks credits (when its API answers): a cap is required, in dollars or credits."),
    code('''if not REAL_GPU:
    lpc.mock(True, api=True)
    with lpc.gpu.rent(CARD, minutes=5, max_usd=1) as s2:      # stops at the end of the block
        s2.run("nvidia-smi")
    print(s2)'''),
]

def notebook(cells):
    return {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                         "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}


def main():
    os.makedirs(OUT, exist_ok=True)
    for i, (name, cells) in enumerate(sorted(NB.items())):
        for j, c in enumerate(cells):
            c["id"] = "%s-%02d" % (name[:2], j)
            src = c["source"]
            c["source"] = [ln + "\n" for ln in src.split("\n")[:-1]] + [src.split("\n")[-1]]
        with open(os.path.join(OUT, name + ".ipynb"), "w", encoding="utf-8") as f:
            json.dump(notebook(cells), f, indent=1, ensure_ascii=False)
            f.write("\n")
    print("wrote %d notebooks to %s" % (len(NB), OUT))


if __name__ == "__main__":
    sys.exit(main())
