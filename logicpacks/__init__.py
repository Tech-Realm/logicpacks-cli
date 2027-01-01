"""LogicPacks for Python: AI models, pictures, video, GPUs, workspaces and deploys from a notebook or a script.

    import logicpacks as lpc
    lpc.login()                                   # browser link + code (never waits for typed input), or LOGICPACKS_API_KEY
    lpc.chat("Explain LoRA in two lines")         # model "smarter" by default; streams
    lpc.chat("What is in this picture?", images=["cat.png"])
    lpc.image("a lighthouse at dawn", dry_run=True)    # the price first; then without dry_run
    lpc.video("waves on a beach", seconds=4)      # progress bar, then a player
    lpc.models(); lpc.use_model(chat="default")
    lpc.keys.add_own("openai")                    # your own key: more models, no LogicPacks credits
    lpc.credits(); lpc.billing(); lpc.billing.status(); lpc.billing.move(to="gpu", amount=5); lpc.access.redeem(code)
    lpc.gpu.price("RTX 3060", minutes=5); lpc.gpu.launch(..., confirm=True); lpc.gpu.exec("nvidia-smi"); lpc.gpu.stop()
    lpc.workspace.exec("ls"); lpc.deploy("myapp/"); lpc.spaces.search("pdf")
    lpc.examples.ls(); lpc.examples.copy()        # the example notebooks

lpc, local-first (no LogicPacks account needed; credits light up by themselves when the LogicPacks API answers):
    ws = lpc.open(".")                            # the coding workspace on this computer (kind="creative" | "hub"); ws.url, ws.stop()
    s = lpc.gpu.rent("RTX4090", max_usd=2)        # your own Vast key, else credits; s.run("nvidia-smi"), s.ssh(), s.cost, s.stop()
    lpc.deploy("site/", target="cloudflare"); lpc.push(".", repo="me/site"); lpc.share(".", role="viewer")
    lpc.gen.image("a fox"); lpc.gen.video("waves") # your OpenAI / Replicate key, else credits
    lpc.ai.chat("hi"); lpc.ai.models()            # own keys, Ollama / LM Studio, else credits
    lpc.connections(); lpc.status()               # what is connected (never a secret); is the API answering

Everything that costs credits takes dry_run=True (or shows its price first). lpc.mock(True) or LOGICPACKS_MOCK=1: nothing leaves this
computer and nothing is charged (the example notebooks run like that in CI). Async: achat, aimage, avideo, Chat.asend.

The same functions as the `lp` command; `import logicpacks` stays fast because every part is imported only when first used.
"""
from lp import __version__  # noqa: F401  (lp/__init__.py holds only the version string)

_NAMES = {
    "login": "_auth", "logout": "_auth", "whoami": "_auth", "Login": "_auth",
    "chat": "_ai", "achat": "_ai", "Chat": "_ai", "Reply": "_ai", "estimate": "_ai", "tool_schema": "_ai",
    "image": "_ai", "aimage": "_ai", "images": "_ai", "Image": "_ai", "ImageGrid": "_ai",
    "video": "_ai", "avideo": "_ai", "video_result": "_ai", "Video": "_ai",
    "models": "_ai", "use_model": "_ai",
    "credits": "_money",
    "mock": "_base", "Error": "_base", "NeedsLp": "_base", "NotYet": "_base",
    "open": "_local", "stop": "_local", "running": "_local", "LocalWorkspace": "_local",
    "push": "_vcs", "share": "_vcs",
    "status": "_lpc",
}
_MODULES = ("keys", "gpu", "workspace", "deploy", "spaces", "examples", "billing", "access", "settings", "notifications", "zones",
            "gen", "ai", "connections")
__all__ = sorted(list(_NAMES) + list(_MODULES))


def user(*items):
    """One user message from text, pictures and files: lpc.user("Compare these", "a.png", "b.png")."""
    from lp import aiapi
    return aiapi.user(*items)


def __getattr__(name):
    import importlib
    if name in _NAMES:
        v = getattr(importlib.import_module("." + _NAMES[name], __name__), name)
        globals()[name] = v
        return v
    if name in _MODULES:
        m = importlib.import_module("." + name, __name__)
        globals()[name] = m
        return m
    raise AttributeError("module 'logicpacks' has no attribute %r" % name)


def __dir__():
    return __all__ + ["user", "__version__"]
