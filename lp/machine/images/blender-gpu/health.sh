#!/usr/bin/env bash
# outcome: Blender renders a frame with Cycles (GPU when the machine has one) and writes a PNG
. /opt/lp/lib.sh
REQ=False; gpu_present && REQ=True
cat > /tmp/lp-health-scene.py <<PY
import bpy, sys, time
sys.path.insert(0, "/opt/lp/blender"); import lp_gpu as gpu
bpy.ops.wm.read_factory_settings(use_empty=False)
sc = bpy.context.scene; sc.render.engine = "CYCLES"
kind, devs = gpu.use_gpu(require=$REQ)
sc.cycles.samples = 128; sc.render.resolution_x = 960; sc.render.resolution_y = 540
bpy.ops.mesh.primitive_monkey_add(location=(2.2, 0, 0.5)); bpy.ops.object.shade_smooth()
sc.render.filepath = "/tmp/lp-health-blender.png"
t = time.time(); bpy.ops.render.render(write_still=True)
print("LP_RESULT device=%s devs=%s seconds=%.1f" % (kind, devs, time.time() - t))
PY
out=$(blender -b --factory-startup --python /tmp/lp-health-scene.py 2>&1) || { echo "$out" | tail -20; die "blender render failed"; }
res=$(echo "$out" | grep LP_RESULT | sed 's/LP_RESULT //')
[ -s /tmp/lp-health-blender.png ] || die "no PNG written"
sz=$(stat -c %s /tmp/lp-health-blender.png)
addon=no; ls ~/.config/blender/*/scripts/addons/logicpacks_bridge.py >/dev/null 2>&1 && addon=yes
echo "HEALTH OK blender-gpu $(blender -b --version 2>/dev/null | head -1 | tr -d '\n') $res png=${sz}B bridge_addon=$addon"
