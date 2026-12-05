#!/usr/bin/env bash
# outcome: a 0.5B model learns a made-up answer format from 100 rows (held-out exact match goes up), and a GGUF comes out
L=${LP_ROOT:+$LP_ROOT/lp}; L=${L:-/opt/lp}; . "$L/lib.sh" 2>/dev/null
W=${LP_ROOT:+$LP_ROOT/work}; W=${W:-/work}; export LP_GGUF_CONVERT=${LP_GGUF_CONVERT:-${LP_MODEL_CACHE:-$HOME/.cache/lp-models}/llama.cpp/convert_hf_to_gguf.py}
[ -f "$LP_GGUF_CONVERT" ] || export LP_GGUF_CONVERT=/opt/llama.cpp/convert_hf_to_gguf.py
r=$(lp-train-llm smoke --out "$W/smoke" --steps ${LP_SMOKE_STEPS:-200} 2>"$W/smoke.err" | tail -1) || { echo "LP_FAIL: lp-train-llm: $(tail -5 "$W/smoke.err")"; exit 1; }
echo "$r" | python3 -c '
import json,sys
r=json.load(sys.stdin)
g=r.get("gguf") or {}
need_gguf = r["backend"] != "mlx"          # GGUF on a Mac is opt-in (LP_GGUF=1)
v0, v1 = r.get("val_loss_first"), r.get("val_loss_last")
learned = v0 is not None and v1 is not None and v1 < 0.5 * v0
ok = learned and r["exact_after"] >= 0.5 and r["exact_after"] > r["exact_before"] and (g.get("bytes",0) > 50e6 or (not need_gguf and not g))
line = "%s model=%s rows=%d steps=%d exact %.2f->%.2f val_loss %s->%s train=%ss total=%ss gguf=%s(%dMB) sample=%r" % (
  r["backend"], r["model"].split("/")[-1], r["rows"], r["steps"], r["exact_before"], r["exact_after"], r.get("val_loss_first"),
  r.get("val_loss_last"), r["train_s"], r["seconds"], g.get("type"), g.get("bytes",0)//1000000, (r.get("after") or [""])[0][:30])
print(("HEALTH OK train-llm " if ok else "LP_FAIL: train-llm did not learn: ") + line)
sys.exit(0 if ok else 1)'
