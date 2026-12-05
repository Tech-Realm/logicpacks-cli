#!/usr/bin/env bash
. /opt/lp/lib.sh
BV=${LP_BLENDER_VERSION:-4.5.9}
say "blender: packages"
apt_install ca-certificates curl xz-utils libxi6 libxrender1 libxkbcommon0 libsm6 libgl1 libegl1 libxxf86vm1 libxfixes3 libx11-6 libxext6 libglu1-mesa
if [ ! -x /opt/blender/blender ]; then
  say "blender: download $BV"
  curl -fsSL "https://download.blender.org/release/Blender${BV%.*}/blender-${BV}-linux-x64.tar.xz" -o /tmp/blender.tar.xz || die "blender download"
  hb; mkdir -p /opt/blender && tar -xJf /tmp/blender.tar.xz -C /opt/blender --strip-components=1 || die untar; rm -f /tmp/blender.tar.xz
fi
ln -sf /opt/blender/blender /usr/local/bin/blender
mkdir -p /opt/lp/blender /work
cat > /opt/lp/blender/lp_gpu.py <<'PY'
import bpy, sys
def use_gpu(require=False):
    prefs = bpy.context.preferences.addons["cycles"].preferences
    for kind in ("OPTIX", "CUDA", "HIP", "ONEAPI"):
        try:
            prefs.compute_device_type = kind
        except TypeError:
            continue
        prefs.get_devices()
        devs = [d for d in prefs.devices if d.type == kind]
        if devs:
            for d in prefs.devices:
                d.use = d.type == kind
            for sc in bpy.data.scenes:
                sc.cycles.device = "GPU"
            return kind, [d.name for d in devs]
    if require:
        print("LP_FAIL: no GPU device for Cycles"); sys.exit(2)
    for sc in bpy.data.scenes:
        sc.cycles.device = "CPU"
    return "CPU", []
PY
cat > /opt/lp/bin/lp-blender-render <<'SH'
#!/usr/bin/env bash
# lp-blender-render <file.blend> [--frame N | --anim] [--out DIR] [--require-gpu]
f=$1; shift; fr=1; anim=0; out=/work/out/; req=False
while [ $# -gt 0 ]; do case $1 in --frame) fr=$2; shift 2;; --anim) anim=1; shift;; --out) out=$2; shift 2;; --require-gpu) req=True; shift;; *) shift;; esac; done
mkdir -p "$out"
cat > /tmp/lp-gpu-hook.py <<PY
import sys; sys.path.insert(0, "/opt/lp/blender"); import lp_gpu as gpu
k, d = gpu.use_gpu(require=$req); print("LP_DEVICE", k, d)
PY
if [ $anim = 1 ]; then exec blender -b "$f" -E CYCLES --python /tmp/lp-gpu-hook.py -o "${out%/}/f_####" -a
else exec blender -b "$f" -E CYCLES --python /tmp/lp-gpu-hook.py -o "${out%/}/f_####" -f "$fr"; fi
SH
chmod +x /opt/lp/bin/lp-blender-render; ln -sf /opt/lp/bin/lp-blender-render /usr/local/bin/lp-blender-render
# logicpacks_bridge add-on: lp pushes it to /opt/lp/addons/ when it exists on the operator's machine
if [ -f /opt/lp/addons/logicpacks_bridge.py ]; then
  d=$(/opt/blender/blender -b --factory-startup --python-expr 'import bpy;print("LPDIR="+bpy.utils.user_resource("SCRIPTS",path="addons",create=True))' 2>/dev/null | sed -n 's/^LPDIR=//p')
  mkdir -p "$d" && cp /opt/lp/addons/logicpacks_bridge.py "$d/" && \
  /opt/blender/blender -b --factory-startup --python-expr 'import bpy;bpy.ops.preferences.addon_enable(module="logicpacks_bridge");bpy.ops.wm.save_userpref()' >>"$LP_LOG" 2>&1 \
    && say "blender: logicpacks_bridge add-on enabled" || say "blender: add-on present but enabling failed (see $LP_LOG)"
fi
say "blender: ready $(/opt/blender/blender -b --version 2>/dev/null | head -1)"
