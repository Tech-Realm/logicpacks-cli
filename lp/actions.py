"""The LogicPacks product as tools: one catalog for `lp agent` (OpenAI function tools) and `lp mcp` (MCP tools), on top of the
same print-free functions the CLI commands use (lp/studio.py, chatcmd.py, models.py, billing.py, settings.py, notifs.py,
zones.py, accesscodes.py, ownkeys.py). docs/parity/features.json maps every web feature to its command and its tool here;
tests/test_parity.py keeps the three in step.

Every tool answer goes through scrub(): no key value, secret or token ever comes back (own keys are added in a terminal with
`lp keys own add`, never through a tool). Tools that spend or change something are not read_only: lp agent asks first, and MCP
clients see readOnlyHint false. Spending tools take dry_run, and their description says to show the price first.
"""
import json
import re

from .util import LpError

S, I, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
SECRET_KEYS = re.compile(r"^(value|sealed|_box|authorization|cookie)$|(^|_)(key|secret|token|password|passwd|pat)$|apikey|private_?key", re.I)
SECRET_VALUES = re.compile(r"(lpk_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{12,}|r8_[A-Za-z0-9]{12,}|AIza[0-9A-Za-z_-]{20,}|gsk_[A-Za-z0-9]{12,}"
                           r"|xai-[A-Za-z0-9]{12,}|ghp_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|tok_[A-Za-z0-9_-]{12,}"
                           r"|lp_sealed_[0-9a-f]{8,}|Bearer\s+[A-Za-z0-9._~+/-]{12,})")


def scrub(obj):
    """Drop secret-looking fields and mask secret-looking strings anywhere in an answer."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if SECRET_KEYS.search(str(k)) and isinstance(v, str):
                out[k] = "(hidden)"
            else:
                out[k] = scrub(v)
        return out
    if isinstance(obj, list):
        return [scrub(x) for x in obj]
    if isinstance(obj, str):
        return SECRET_VALUES.sub(lambda m: m.group(0)[:6] + "…", obj)
    return obj


class Action:
    def __init__(self, name, cli, desc, props, run, req=(), read_only=True, spends=False, destructive=False):
        self.name, self.cli, self.desc, self.props, self.req = name, cli, desc, props, tuple(req)
        self.run_fn, self.read_only, self.spends, self.destructive = run, read_only, spends, destructive

    def check(self, args):
        a = dict(args or {})
        miss = [k for k in self.req if a.get(k) in (None, "")]
        if miss:
            raise LpError("%s needs %s" % (self.name, ", ".join(miss)))
        for k, v in list(a.items()):
            t = (self.props.get(k) or {}).get("type")
            if t == "integer" and v is not None and not isinstance(v, bool):
                try:
                    a[k] = int(v)
                except (TypeError, ValueError):
                    raise LpError("%s: %s is a whole number" % (self.name, k))
            if t == "boolean" and isinstance(v, str):
                a[k] = v.strip().lower() in ("1", "true", "yes", "on")
        return a

    def run(self, args):
        return scrub(self.run_fn(self.check(args)))

    def agent_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": self.desc + " (CLI: lp %s)" % self.cli,
                                                 "parameters": {"type": "object", "properties": self.props, "required": list(self.req)}}}

    def mcp_tool(self):
        ann = {"readOnlyHint": self.read_only, "destructiveHint": self.destructive, "openWorldHint": True, "title": self.desc.split(".")[0][:60]}
        return {"name": self.name, "description": self.desc + " (CLI: lp %s)" % self.cli, "annotations": ann,
                "inputSchema": {"type": "object", "properties": self.props, "required": list(self.req)}}


# ------------------------------------------------------------------ the runs (print-free modules only)
def _image(a):
    from . import studio
    return studio.image(a["prompt"], a.get("model"), a.get("size"), a.get("ratio"), _safe_out(a.get("output")), bool(a.get("dry_run")))


def _video(a):
    from . import studio
    return studio.video(a["prompt"], a.get("model"), a.get("seconds"), a.get("size"), a.get("ratio"), _safe_out(a.get("output")),
                        bool(a.get("dry_run")), wait=bool(a.get("wait", False)))


def _video_status(a):
    from . import studio
    return studio.video_status(a["id"])


def _safe_out(p):
    """A file name for a tool to write: inside the current folder, and not over a file that is already there."""
    import os
    if not p:
        return None
    full = os.path.realpath(os.path.join(os.getcwd(), os.path.expanduser(str(p))))
    here = os.path.realpath(os.getcwd())
    if os.path.commonpath([full, here]) != here:
        raise LpError("save inside the current folder (got %s)" % p)
    if os.path.exists(full):
        raise LpError("%s is already there: pick another name" % p)
    return full


def _video_save(a):
    from . import studio
    d = studio.video_status(a["id"])
    if d.get("status") != "completed":
        return dict(d, saved=None, note="not done yet")
    return dict(d, saved=studio.video_save(a["id"], _safe_out(a.get("save_to")) or _safe_out("video-%s.mp4" % str(a["id"])[-8:])))


def _media_models(a):
    from . import studio
    return {"models": studio.media_models(a.get("kind"))}


def _ask(a):
    from . import chatcmd
    return chatcmd.ask(a["question"], a.get("model"), a.get("files") or ())


def _models(a):
    from . import models
    d = {"models": models.listing(a.get("kind"))}
    if a.get("kind") in (None, "chat"):
        try:
            d["own"] = models.own_listing()          # own:<provider>/<model>, straight to the provider, 0 credits
        except LpError:
            pass
    return d


def _models_use(a):
    from . import models
    return models.use(a["model"], bool(a.get("here")))


def _billing(a):
    from . import billing
    return billing.summary()


def _billing_usage(a):
    from . import billing
    return billing.usage(a.get("days") or 30, a.get("by") or "day")


def _topup(a):
    from . import billing
    return billing.topup(open_browser=False)


def _settings_get(a):
    from . import settings
    return settings.effective()


def _settings_set(a):
    from . import settings
    ch = {k: a[k] for k in settings.FIELDS if k in a}
    if not ch:
        raise LpError("give at least one of: %s" % ", ".join(settings.FIELDS))
    return settings.put(ch, here=bool(a.get("here")))


def _notifs(a):
    from . import notifs
    return notifs.items()


def _notifs_read(a):
    from . import notifs
    return notifs.mark_read(a.get("upto"))


def _share(a):
    from . import zones
    return zones.share(a["who"], a.get("preset"), a.get("role"), a.get("project"), a.get("machine"), bool(a.get("confirm_yolo")))


def _shares(a):
    from . import zones
    return zones.listing(a.get("machine"))


def _unshare(a):
    from . import zones
    return zones.unshare(a["invite"], a.get("machine"))


def _zones_ls(a):
    from . import zones
    return zones.zones_ls(a.get("machine"))


def _zones_set(a):
    from . import zones
    z = a.get("zones")
    if isinstance(z, str):
        try:
            z = json.loads(z)
        except ValueError:
            raise LpError("zones must be a JSON object")
    return zones.set_zones(a["invite"], a.get("preset"), z, a.get("machine"), bool(a.get("confirm_yolo")))


def _presets(a):
    from . import zones
    return zones.presets(a.get("machine"))


def _codes(a):
    from . import accesscodes
    act = a.get("action") or "list"
    if act == "new":
        return accesscodes.new_invite()
    if act == "send":
        return accesscodes.send(a.get("email"))
    return accesscodes.codes()


def _redeem(a):
    from . import accesscodes
    return accesscodes.redeem(a["code"])


def _own_ls(a):
    from . import ownkeys
    return ownkeys.ls()


def _own_test(a):
    from . import ownkeys
    if a.get("provider") and not a.get("media"):
        return ownkeys.test_slot(a["provider"])
    return ownkeys.test("media" if a.get("media") else "coding")


def _own_pays(a):
    from . import ownkeys
    return ownkeys.pays(a["pays"], "media" if a.get("media") else "coding")


def _own_rm(a):
    from . import ownkeys
    if a.get("provider") and not a.get("media"):
        return ownkeys.rm_slot(a["provider"])
    return ownkeys.rm("media" if a.get("media") else "coding")


def _own_add(a):
    prov = str(a.get("provider") or "<provider>")
    cmd = "lp keys own add custom --name NAME --base-url URL" if prov.lower() in ("custom", "openai-compatible") else "lp keys own add %s" % prov
    raise LpError("own keys are added in a terminal so the key never passes through an AI: ask the person to run `%s`" % cmd)


def _access_keys(a):
    from . import mcp
    return mcp._json(["access-keys", "ls"])


def _ws(fn, *keys):
    def run(a):
        from . import wsweb
        return getattr(wsweb, fn)(*[a.get(k) for k in keys])
    return run


def _ws_power(act):
    def run(a):
        from . import mcp
        return mcp._json(["machine", act] + ([a["machine"]] if a.get("machine") else []))
    return run


def _plan_status(a):
    from . import plan
    return plan.status()


def _plan_move(a):
    from . import plan
    return plan.move(a["to"], a.get("amount"), a.get("units"))


def _plan_always_on(a):
    from . import plan
    return plan.always_on(a["app"])


ACTIONS = [
    Action("studio_image", "image", "Make one picture with Creative Studio's models and save it to a file. Costs credits: call with "
           "dry_run=true first and tell the person the price.", {"prompt": S, "model": S, "size": S, "ratio": S, "output": S, "dry_run": B},
           _image, ["prompt"], read_only=False, spends=True),
    Action("studio_video", "video", "Start a video with Creative Studio's models (wait=true waits and saves it; videos take minutes). "
           "Costs credits: call with dry_run=true first and tell the person the price.",
           {"prompt": S, "model": S, "seconds": I, "size": S, "ratio": S, "output": S, "dry_run": B, "wait": B},
           _video, ["prompt"], read_only=False, spends=True),
    Action("studio_video_status", "video --status", "Where a started video is.", {"id": S}, _video_status, ["id"]),
    Action("studio_video_save", "video --save", "Save a finished video to a new file in the current folder.",
           {"id": S, "save_to": S}, _video_save, ["id"], read_only=False),
    Action("studio_models", "image --models", "Image and video models with their credits (cheapest first, as in Creative Studio).",
           {"kind": {"type": "string", "enum": ["image", "video"]}}, _media_models),
    Action("ai_ask", "ask", "Ask the person's LogicPacks AI one question (their default model, else Default). Uses a little of their AI.",
           {"question": S, "model": S, "files": {"type": "array", "items": S}}, _ask, ["question"], read_only=False, spends=True),
    Action("models_list", "models", "The models this account can use, with prices and badges (Default, Smarter, Priority, own key); "
           "own: the models of the person's own keys on this computer (own:<provider>/<model>, 0 credits).",
           {"kind": {"type": "string", "enum": ["chat", "image", "video"]}}, _models),
    Action("models_use", "models use", "Set the default chat model for lp agent, ask and chat (account, or here=true for this folder).",
           {"model": S, "here": B}, _models_use, ["model"], read_only=False),
    Action("plan_status", "plan", "The plan: workspace hours used of the month's, build minutes, this month's balance with what it is up to "
           "(GPU minutes, images, workspace hours), deploy credits, app slots used, and the included always-on app.", {}, _plan_status),
    Action("plan_move", "plan move", "Move part of this month's unused AI share to GPU minutes (to=gpu, amount in minutes) or workspace "
           "hours (to=hours, amount in hours). Tell the person what it moves and ask first.",
           {"to": {"type": "string", "enum": ["gpu", "hours"]}, "amount": {"type": "number"}, "units": I}, _plan_move, ["to"],
           read_only=False),
    Action("plan_always_on", "plan always-on", "Make an app the plan's included always-on app (the one that was then sleeps when idle). "
           "Ask first.", {"app": S}, _plan_always_on, ["app"], read_only=False),
    Action("billing_summary", "billing", "Plan, AI balance, pay-as-you-go left, compute and GPU credits, grants.", {}, _billing),
    Action("billing_usage", "billing usage", "AI usage per day, model or pack.",
           {"days": I, "by": {"type": "string", "enum": ["day", "model", "pack"]}}, _billing_usage),
    Action("billing_topup_link", "billing topup", "The Billing page link where the person adds credits in their browser. Never "
           "ask for card details; give the person the link (open_url opens it).", {}, _topup),
    Action("settings_get", "settings", "The person's settings (default model, approval, theme, notifications, telemetry, credits a day) "
           "and where each comes from.", {}, _settings_get),
    Action("settings_set", "settings set", "Change settings (synced with the web's Settings; here=true: this folder only).",
           {"model": S, "approval": {"type": "string", "enum": ["ask", "auto", "never-ask"]}, "theme": {"type": "string", "enum": ["system", "dark", "light"]},
            "notifications": B, "telemetry": B, "day_credits": {"type": "number"}, "here": B}, _settings_set, read_only=False),
    Action("notifications_list", "notifications", "The bell: invites and deploys for the person, unread first.", {}, _notifs),
    Action("notifications_read", "notifications read", "Mark the bell's items read (up to an id).", {"upto": I}, _notifs_read, read_only=False),
    Action("workspace_share", "workspace share", "Invite someone (@handle or email) to a project of the person's workspace with a Zones "
           "preset (sandboxed, developer, contributor; yolo needs confirm_yolo) or as a viewer (role viewer). Ask the person first.",
           {"who": S, "preset": S, "role": {"type": "string", "enum": ["viewer", "developer"]}, "project": S, "machine": S, "confirm_yolo": B},
           _share, ["who"], read_only=False),
    Action("workspace_shares", "workspace shares", "Who is invited to the workspace, their roles and zones.", {"machine": S}, _shares),
    Action("workspace_unshare", "workspace unshare", "Remove an invited person (their access ends at once). Ask the person first.",
           {"invite": S, "machine": S}, _unshare, ["invite"], read_only=False, destructive=True),
    Action("workspace_start", "workspace start", "Start the person's workspace (default: the last used).", {"machine": S},
           _ws_power("start"), read_only=False),
    Action("workspace_stop", "workspace stop", "Stop the person's workspace (files stay). Ask first.", {"machine": S},
           _ws_power("stop"), read_only=False, destructive=True),
    Action("workspace_usage", "workspace usage", "What a workspace used, and its memory, processor and storage now (never wakes it).",
           {"machine": S}, _ws("usage", "machine")),
    Action("workspace_keep", "workspace keep", "Keep the workspace: moves the date it would be put away.", {"machine": S},
           _ws("keep", "machine"), read_only=False),
    Action("workspace_schedules", "workspace schedules", "Scheduled runs of a sleeping workspace.", {"machine": S},
           _ws("schedules", "machine")),
    Action("workspace_schedule", "workspace schedule", "Run a one-line command every every_min minutes in the workspace. Ask first.",
           {"cmd": S, "every_min": I, "machine": S}, _ws("schedule", "cmd", "every_min", "machine"), ["cmd", "every_min"], read_only=False),
    Action("workspace_invites", "workspace invites", "Invites other people sent to this person.", {}, _ws("invites_to_me")),
    Action("workspace_accept", "workspace accept", "Accept an invite (its link or id).", {"what": S}, _ws("accept", "what"), ["what"],
           read_only=False),
    Action("workspace_public", "workspace public", "Turn an app's public link on or off. Ask first.",
           {"port": I, "on": B, "machine": S}, _ws("public", "port", "on", "machine"), ["port", "on"], read_only=False),
    Action("zones_list", "zones ls", "Each invited person's preset and zones (terminal, keys, coding, studio, GPU, deploy, apps, network).",
           {"machine": S}, _zones_ls),
    Action("zones_set", "zones set", "Set one invited person's zones: a preset, or zones (JSON object) on top of what they have. Ask first.",
           {"invite": S, "preset": S, "zones": {"type": "object"}, "machine": S, "confirm_yolo": B}, _zones_set, ["invite"], read_only=False, destructive=True),
    Action("zones_presets", "zones preset ls", "The presets (ours and the person's own) with their zones.", {"machine": S}, _presets),
    Action("invite_codes", "invite codes", "The person's invite codes for LogicPacks (list), a new friend invite (new), or mail a code "
           "(send, with email; ask first).", {"action": {"type": "string", "enum": ["list", "new", "send"]}, "email": S}, _codes,
           read_only=False),
    Action("invite_redeem", "invite redeem", "Use an invite code the person got (founder, Free plan or event code).", {"code": S},
           _redeem, ["code"], read_only=False),
    Action("own_keys_list", "keys own ls", "The person's own provider keys (masked): with LogicPacks (their keys, the workspace and "
           "media keys, who pays, where used) and on this computer (keys for direct calls, custom endpoints). Never the key itself.",
           {}, _own_ls),
    Action("own_keys_add", "keys own add", "Own keys are added by the person in a terminal (`lp keys own add <provider>`): this tool "
           "only says so; never ask for a key in the chat.", {"provider": S}, _own_add, read_only=False),
    Action("own_keys_test", "keys own test", "One free call to the provider with the person's own key (provider: one of their keys, "
           "e.g. openai or a custom endpoint's name).", {"media": B, "provider": S}, _own_test, read_only=False),
    Action("own_keys_pays", "keys own use", "Who pays: the person's own key (own) or LogicPacks credits (credits).",
           {"pays": {"type": "string", "enum": ["own", "credits"]}, "media": B}, _own_pays, ["pays"], read_only=False),
    Action("own_keys_remove", "keys own rm", "Remove the person's saved own key (back to credits); provider: one of their keys (openai, "
           "a custom endpoint's name), with LogicPacks and on this computer. Ask first.", {"media": B, "provider": S}, _own_rm,
           read_only=False, destructive=True),
    Action("access_keys_list", "access-keys ls", "The person's managed LogicPacks keys (names, services, limits; never the secret).",
           {}, _access_keys),
]
BY_NAME = {x.name: x for x in ACTIONS}


def agent_tools():
    return [x.agent_schema() for x in ACTIONS]


def read_only(name):
    x = BY_NAME.get(name)
    return bool(x and x.read_only)


def run(name, args):
    """For lp agent: a JSON string (errors as 'error: ...')."""
    x = BY_NAME.get(name)
    if not x:
        return "error: no tool named %s" % name
    try:
        return json.dumps(x.run(args), indent=1, default=str)[:30000]
    except LpError as e:
        return "error: %s" % scrub(str(e))
    except (KeyError, TypeError, ValueError) as e:
        return "error: bad arguments for %s: %s" % (name, scrub(str(e)))
    except Exception as e:      # one bad call must not end the agent's session
        return "error: %s failed: %s" % (name, scrub("%s: %s" % (type(e).__name__, e))[:500])


MCP_TOOLS = [x.mcp_tool() for x in ACTIONS]


def mcp_handlers(M=None):
    def h(x):
        def call(a):
            try:
                return x.run(a)
            except LpError as e:
                raise (M.ToolError(scrub(str(e))) if M is not None else e)
            except (KeyError, TypeError, ValueError) as e:
                if M is None:
                    raise
                raise M.ToolError("bad arguments for %s: %s" % (x.name, scrub(str(e))))
        return call
    return {x.name: h(x) for x in ACTIONS}
