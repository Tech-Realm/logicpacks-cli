#!/usr/bin/env bash
# outcome: a FLUX.1-schnell LoRA trains 100 steps on a 10-image style set and renders a sample with the trigger word
. /opt/lp/lib.sh
gpu_present || die "no GPU"
r=$(lp-train-diffusion smoke --out /work/smoke --steps ${LP_SMOKE_STEPS:-100} 2>/work/smoke.err | tail -1) || die "lp-train-diffusion: $(tail -3 /work/smoke.err)"
echo "$r" | python3 -c '
import json,sys,os
r=json.load(sys.stdin)
ok = r["lora_bytes"] > 1e6 and r["samples"] and all(os.path.getsize(s) > 10000 for s in r["samples"])
print(("HEALTH OK train-diffusion " if ok else "LP_FAIL: ") + "%s steps=%d lora=%dMB loss %s->%s samples=%s gpu=%s %ss" % (
  r["model"].split("/")[-1], r["steps"], r["lora_bytes"]//1000000, r["loss_first"], r["loss_last"], ",".join(r["samples"]), r.get("gpu"), r["seconds"]))
sys.exit(0 if ok else 1)'
