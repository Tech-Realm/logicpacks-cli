"""What `lpws hub` shows top right. One JSON line:

    python -m lp.lpc.hubinfo
    {"mode": "credits", "text", "handle", "plan", "credits": {...}, "signed_in": true, "api": true}
    {"mode": "own", "text": "Using your own keys", "signed_in": false, "offer": true}   (the page offers Sign in / Use my own keys)

Source: lp.lpc.account.summary() (M14a, release-window/lpc-account.md): cached account, no secrets, never blocks on the network.
Credits light up by themselves when the person is signed in and the LogicPacks API is not known to be down.
"""
import json
import sys

OWN = {"mode": "own", "text": "Using your own keys", "signed_in": False, "offer": True}


def _credits_text(c):
    if not isinstance(c, dict):
        return ""
    ai = c.get("ai_usd")
    if isinstance(ai, (int, float)):
        return "%d AI credits" % round(ai * 100)   # 1 credit = $0.01, never shown in dollars
    return ""


def info():
    try:
        from . import account
        s = account.summary()
    except Exception:
        return dict(OWN)
    if not isinstance(s, dict) or not s.get("signed_in"):
        return dict(OWN)
    who = "@" + s["handle"] if s.get("handle") else "Signed in"
    base = {"signed_in": True, "handle": s.get("handle"), "plan": s.get("plan"), "credits": s.get("credits"), "api": s.get("api")}
    if s.get("api") is False:
        return dict(base, mode="own", text=who + " · LogicPacks is not answering, using your own keys")
    ct = _credits_text(s.get("credits"))
    return dict(base, mode="credits", text=who + (" · " + ct if ct else ""))


def main():
    print(json.dumps(info()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
