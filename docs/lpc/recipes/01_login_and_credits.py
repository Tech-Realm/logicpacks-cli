"""Recipe 1: sign in to your LogicPacks account and see what you can use.

    python 01_login_and_credits.py            # mock mode: no network, no keys, nothing charged
    python 01_login_and_credits.py --real     # your real account (browser link + code, like `lpc login`)

Signing in is optional: lpc works with your own keys and local tools. When you are signed in and the LogicPacks API
answers, your credits (AI, Studio, GPU) and the keys in your LogicPacks vault light up by themselves. Keys are used
through placeholders and are never printed.
Exit codes: 0 done, 77 a piece this recipe needs is not in this version of logicpacks yet.
"""
import os
import sys

REAL = "--real" in sys.argv
if not REAL:
    os.environ["LOGICPACKS_MOCK"] = "1"          # nothing leaves this computer, nothing is charged

import logicpacks as lpc  # noqa: E402


def main():
    # 1. Sign in. Order: api_key=..., LOGICPACKS_API_KEY, the key `lpc login` / `lp login` saved here, else the browser
    #    device flow (a link and a code; it never reads typed input). In a terminal it waits for the browser.
    me = lpc.login()
    print(me)

    # 2. Who is signed in (no secret in it).
    print(lpc.whoami())

    # 3. What is left: AI dollars, GPU credits, compute credits. A part that cannot be read says why instead of failing.
    print(lpc.credits())

    # 4. lpc's local-first check (newer SDKs): is the LogicPacks API answering, are credits on right now.
    if hasattr(lpc, "status"):
        st = lpc.status()
        print(st)
        if st.get("credits") != "on":
            print("Credits are off right now: own keys and local tools still work.")
    else:
        print("(lpc.status() comes with a newer logicpacks; credits() above already says what can be read)")


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
