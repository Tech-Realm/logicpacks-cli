"""`lp notify <channel> <message|--run id>`: post to Discord / Slack / Telegram / email with a vault key, sealed.

Discord + Slack: the webhook URL is the secret. lp sends {kind, key, payload} to keyd's control API; keyd opens the URL
itself (host must be in the key's allowed hosts: discord.com / hooks.slack.com by default) and returns only the status.
Telegram: the bot token goes into https://api.telegram.org/bot<placeholder>/sendMessage through the keyd proxy.
Email: Resend API, Authorization: Bearer <placeholder>, through the keyd proxy.
The lp process never holds the value in any case.
"""
import json
import os
import urllib.request

from . import util
from .util import LpError

DEFAULT_HOSTS = {"discord": ["discord.com", "discordapp.com"], "slack": ["hooks.slack.com"],
                 "telegram": ["api.telegram.org"], "email": ["api.resend.com"]}


def channels():
    return util.load_json(util.path("channels.json"), {}) or {}


def cmd_channel_add(a):
    from . import vault
    meta = vault.Vault().meta()
    if a.key not in meta:
        raise LpError("no key %s in the vault; add it first: lp key add %s --hosts %s" % (a.key, a.key, ",".join(DEFAULT_HOSTS[a.type])))
    if a.type == "telegram" and not a.chat_id:
        raise LpError("telegram needs --chat-id")
    if a.type == "email" and not (a.to and a.frm):
        raise LpError("email needs --to and --from")
    c = channels()
    c[a.name] = {"type": a.type, "key": a.key, "chat_id": a.chat_id, "to": a.to, "from": a.frm, "provider": a.provider}
    util.save_json(util.path("channels.json"), c)
    if not meta[a.key].get("hosts"):
        print("note: key %s has no allowed hosts: lp key policy %s --hosts %s" % (a.key, a.key, ",".join(DEFAULT_HOSTS[a.type])))
    print("channel %s (%s via key %s)" % (a.name, a.type, a.key))
    return 0


def cmd_channel_ls(a):
    if not channels():
        print("no channels yet (lp channel add NAME --type slack|discord|telegram|email --key KEY)")
    for n, c in sorted(channels().items()):
        print("%-20s %-9s key=%s%s" % (n, c["type"], c["key"], " chat=%s" % c["chat_id"] if c.get("chat_id") else ""))
    return 0


def cmd_channel_rm(a):
    c = channels()
    c.pop(a.name, None)
    util.save_json(util.path("channels.json"), c)
    print("removed %s" % a.name)
    return 0


def run_summary(run_id):
    r = util.load_json(util.path("runs", run_id + ".json"))
    if not r:
        raise LpError("no run %s (lp runs)" % run_id)
    done = sum(1 for s in r["steps"] if s["ok"])
    if r["ok"]:
        return "Workflow %s passed: %d/%d steps + final checks (run %s)." % (r["workflow"], done, len(r["steps"]), r["id"])
    return "Workflow %s STOPPED at %s after %d/%d steps (run %s)." % (r["workflow"], r.get("failed"), done, len(r["steps"]), r["id"])


def _via_proxy(key, method, url, headers, body):
    from . import runner
    env, note = runner.prepare_env([key])
    if key not in env:
        raise LpError("key %s not available" % key)
    proxy = env["HTTP_PROXY"]
    ph = env[key]
    url = url.replace("{KEY}", ph)
    headers = {k: v.replace("{KEY}", ph) for k, v in headers.items()}
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    import ssl
    ctx = ssl.create_default_context(cafile=env["SSL_CERT_FILE"])
    opener = urllib.request.build_opener(handler, urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with opener.open(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        raise LpError("channel returned %d" % e.code)
    finally:
        try:
            from . import keyd
            keyd.control("/_lp/session", {"session": env["LP_SESSION"]}, method="DELETE")
        except Exception:
            pass


def send(channel, text):
    c = channels().get(channel)
    if not c:
        raise LpError("no channel %s (lp channel add)" % channel)
    t = c["type"]
    if t in ("discord", "slack"):
        from . import keyd
        keyd.ensure_running()
        payload = {"content": text} if t == "discord" else {"text": text}
        r = keyd.control("/_lp/webhook", {"key": c["key"], "payload": payload}, timeout=40)
        if not r.get("ok"):
            raise LpError("webhook failed: %s" % r.get("error"))
        return r.get("status")
    if t == "telegram":
        base = os.environ.get("LP_NOTIFY_TELEGRAM_BASE", "https://api.telegram.org")
        return _via_proxy(c["key"], "POST", base + "/bot{KEY}/sendMessage", {"Content-Type": "application/json"},
                          json.dumps({"chat_id": c["chat_id"], "text": text}).encode())
    if t == "email":
        base = os.environ.get("LP_NOTIFY_RESEND_BASE", "https://api.resend.com")
        return _via_proxy(c["key"], "POST", base + "/emails", {"Content-Type": "application/json", "Authorization": "Bearer {KEY}"},
                          json.dumps({"from": c["from"], "to": [c["to"]], "subject": text[:78], "text": text}).encode())
    raise LpError("unknown channel type %s" % t)


def cmd_notify(a):
    if a.run:
        text = run_summary(a.run) + ((" " + a.message) if a.message else "")
    elif a.message:
        text = a.message
    else:
        raise LpError("give a message or --run <id>")
    s = send(a.channel, text)
    print("posted to %s (status %s)" % (a.channel, s))
    return 0
