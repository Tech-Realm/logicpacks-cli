"""Live probe (by hand, not in the suite): the tool step -> follow-up flow of `lp agent --tui` on EVERY chat model the account's
picker lists (aiapi.models("chat")), against the real gateway.

It drives lp.agent.Agent headless, the same core the TUI drives, with a sink that records what the TUI would draw (text deltas,
step start/end, usage), in auto mode. Per model, in one session:
  turn 1: a task that needs a tool step (write_file), then a follow-up answer in words; probe.txt must exist with the word;
  turn 2: a second user turn in the same session: another tool step (edit_file), then a follow-up answer again.

    LOGICPACKS_API_KEY=... python3 tests/live_tui_followup.py [--budget 0.60] [--max-tokens 700] [--home DIR] [--only id,id]

Spend: each model's worst case (calls x (prompt + max tokens) at the listed price) is checked against what is left of --budget
before it runs; models that would go over are skipped, not run. The key is never printed. Exit 1 when any model fails."""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

T1 = ("Use the write_file tool to create the file probe.txt containing exactly the word pineapple. "
      "After the tool result, answer with one short sentence that says what you did.")
T2 = ("Now use the edit_file tool to change pineapple to mango in probe.txt. "
      "After the tool result, answer with one short sentence that says what you did.")


class Rec:
    """The TUI's sink: what it would draw, with times."""

    def __init__(self):
        self.ev = []

    def text(self, t):
        self.ev.append(("text", time.time(), t))

    def step(self, sid, name, args, preview, dangerous):
        self.ev.append(("step", time.time(), name))

    def step_end(self, sid, status, result=""):
        self.ev.append(("step_end", time.time(), status))

    def usage(self, t_in, t_out):
        self.ev.append(("usage", time.time(), (t_in, t_out)))


class AutoUI:
    interactive, auto = True, True

    def approve(self, name, args, preview):
        return True

    def todos(self, todos):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=float, default=0.60, help="USD for the whole probe (default 0.60)")
    ap.add_argument("--max-tokens", type=int, default=700)
    ap.add_argument("--home", help="LP_HOME to use (default: a fresh temp folder)")
    ap.add_argument("--only", help="comma-separated model ids")
    a = ap.parse_args()
    if not os.environ.get("LOGICPACKS_API_KEY"):
        sys.exit("set LOGICPACKS_API_KEY (it is never printed)")
    home = a.home or tempfile.mkdtemp(prefix="lp-live-tui-")
    os.makedirs(home, exist_ok=True)
    os.environ["LP_HOME"] = home
    os.environ.setdefault("LP_NO_UPDATE_CHECK", "1")
    from lp import agent, aiapi

    max_tokens = a.max_tokens

    class Gw(agent.Gateway):
        def chat(self, body, on_text=None):
            return super().chat(dict(body, max_tokens=max_tokens), on_text)

    gw = Gw()
    aiapi._gw = gw
    rows = [m for m in aiapi.models("chat", refresh=True) if m["available"]]
    if a.only:
        want = a.only.split(",")
        rows = [m for m in rows if m["id"] in want]
    gw.check()
    bal0 = gw.balance_usd
    left0 = gw.tokens_left()[0]
    prompt = agent.est_tokens([{"role": "system", "content": agent.system_prompt(home, "x", "auto")}]) + len(json.dumps(agent.TOOLS)) // 3
    print("live probe: %d chat models in the picker: %s" % (len(rows), ", ".join("%s%s" % (m["id"], " (%s)" % m["label"] if m["label"] else "") for m in rows)))
    print("prompt ~%d tokens per call, max_tokens %d, budget $%.2f" % (prompt, max_tokens, a.budget))
    spent_est, results = 0.0, []
    for m in rows:
        mid = m["id"]
        price = m.get("price_usd") or {}
        pin, pout = price.get("in"), price.get("out")
        if not isinstance(pin, (int, float)):
            pin, pout = (m.get("payg_usd") or {}).get("in"), (m.get("payg_usd") or {}).get("out")
        if m.get("own_key"):
            pin = pout = 0.0
        if not isinstance(pin, (int, float)):
            results.append((mid, "SKIP", "no price listed", None))
            continue
        worst = 4 * ((prompt + 1500) * pin + max_tokens * (pout or 0)) / 1e6
        if spent_est + worst > a.budget:
            results.append((mid, "SKIP", "worst case $%.3f would pass the budget ($%.3f used)" % (worst, spent_est), None))
            continue
        work = tempfile.mkdtemp(prefix="w-", dir=home)
        s = {"id": agent.new_id(), "cwd": work, "created": time.time(), "model": mid, "messages": [],
             "usage": {"in": 0, "out": 0, "calls": 0}}
        rec = Rec()
        ag = agent.Agent(gw, s, AutoUI(), stream=True, quiet=True, sink=rec)
        ag.mode = "auto"
        f = os.path.join(work, "probe.txt")
        problems, times = [], []
        for n, (task, word, tool) in enumerate(((T1, "pineapple", "write_file"), (T2, "mango", "edit_file")), 1):
            k = len(rec.ev)
            t = time.time()
            try:
                final = ag.turn(task)
            except Exception as e:     # noqa: BLE001
                problems.append("turn %d: %s: %s" % (n, type(e).__name__, str(e)[:200]))
                times.append(time.time() - t)
                break
            times.append(time.time() - t)
            ev = rec.ev[k:]
            steps = [e[2] for e in ev if e[0] == "step"]
            ends = [i for i, e in enumerate(ev) if e[0] == "step_end"]
            after = "".join(e[2] for i, e in enumerate(ev) if e[0] == "text" and ends and i > ends[-1])
            try:
                body = open(f, encoding="utf-8").read()
            except OSError:
                body = None
            if tool not in steps:
                problems.append("turn %d: no %s step (steps: %s)" % (n, tool, steps or "none"))
            if body is None or word not in body.lower():
                problems.append("turn %d: probe.txt %s" % (n, "missing" if body is None else "is %r" % body[:60]))
            if len((final or "").split()) < 2:
                problems.append("turn %d: no follow-up words after the step (final %r)" % (n, (final or "")[:80]))
            elif len(after.split()) < 2:
                problems.append("turn %d: the follow-up words did not stream after the step" % n)
        us = s["usage"]
        cost = (us["in"] * pin + us["out"] * (pout or 0)) / 1e6
        spent_est += cost
        results.append((mid, "FAIL" if problems else "PASS", "; ".join(problems), {"turn_s": [round(x, 1) for x in times], "calls": us["calls"],
                                                                                    "in": us["in"], "out": us["out"], "usd_est": round(cost, 4)}))
        r = results[-1]
        print("%-4s %-28s %s %s" % (r[1], mid, json.dumps(r[3]), r[2]), flush=True)
        shutil.rmtree(work, ignore_errors=True)
    gw.check()
    print("\nmodel                          result  turn1 s  turn2 s  calls  tokens in  out    est $")
    for mid, res, why, d in results:
        if d:
            ts = d["turn_s"] + [None] * (2 - len(d["turn_s"]))
            print("%-30s %-6s  %7s  %7s  %5d  %9d  %5d  %.4f%s" % (mid, res, ts[0], ts[1], d["calls"], d["in"], d["out"], d["usd_est"],
                                                                    ("  " + why) if why else ""))
        else:
            print("%-30s %-6s  %s" % (mid, res, why))
    tin = sum(d["in"] for *_, d in results if d)
    tout = sum(d["out"] for *_, d in results if d)
    real = (bal0 - gw.balance_usd) if isinstance(bal0, (int, float)) and isinstance(gw.balance_usd, (int, float)) else None
    print("\ntotal: %d tokens in, %d out, ~$%.4f at the listed prices%s; tokens left %s -> %s" % (
        tin, tout, spent_est, "" if real is None else ", balance moved by $%.4f" % real, left0, gw.tokens_left()[0]))
    return 1 if any(r[1] == "FAIL" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
