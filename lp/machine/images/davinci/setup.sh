#!/usr/bin/env bash
. /opt/lp/lib.sh
say "davinci: packages"
apt_install ca-certificates curl unzip xvfb xdotool x11-utils x11-apps imagemagick ffmpeg python3 sudo dbus-x11 libapr1 libaprutil1 \
  libxcb-composite0 libxcb-cursor0 libxcb-xinerama0 libxcb-xinput0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 \
  libxcb-render-util0 libxcb-shape0 libxcb-xfixes0 libxcb-xkb1 libxkbcommon-x11-0 libglu1-mesa libgl1 libegl1 libasound2 libfuse2 \
  fakeroot ocl-icd-libopencl1 libxrandr2 libxtst6 libnss3 libxcomposite1 libxdamage1 libxss1 libgbm1 libxi6 libsm6 libice6 \
  libdbus-1-3 libpulse0 libglib2.0-0 libxv1 x11vnc novnc websockify
if ! have vglrun; then
  retry curl -fsSL -o /tmp/vgl.deb https://github.com/VirtualGL/virtualgl/releases/download/3.1.1/virtualgl_3.1.1_amd64.deb || die "virtualgl download"
  apt-get install -y -qq /tmp/vgl.deb >>"$LP_LOG" 2>&1 || die "virtualgl install"
fi
id editor >/dev/null 2>&1 || useradd -m -s /bin/bash editor
echo 'editor ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/editor   # the installer elevates with sudo; single-use rented box only
mkdir -p /work/resolve && chown -R editor:editor /work
if [ ! -x /opt/resolve/bin/resolve ]; then
  hb
  zip=$(ls /work/resolve/DaVinci_Resolve_*_Linux.zip 2>/dev/null | grep -v Studio | head -1)
  if [ -n "$zip" ]; then  # supplied by the end user (lp machine cp <zip> <id>:/work/resolve/) - one seat, deleted with the machine
    say "davinci: using supplied $(basename $zip)"; mv "$zip" /tmp/resolve.zip; ver=$(basename $zip | sed 's/DaVinci_Resolve_//; s/_Linux.zip//')
  else
  say "davinci: download Resolve (free) from Blackmagic"
  meta=$(curl -fsSL -A 'Mozilla/5.0' https://www.blackmagicdesign.com/api/support/latest-stable-version/davinci-resolve/linux) || die "bmd version api"
  did=$(echo "$meta" | python3 -c 'import json,sys;print(json.load(sys.stdin)["linux"]["downloadId"])')
  ver=$(echo "$meta" | python3 -c 'import json,sys;d=json.load(sys.stdin)["linux"];print("%s.%s.%s"%(d["major"],d["minor"],d["releaseNum"]))')
  body=$(python3 -c 'import json,os;print(json.dumps({"firstname":os.environ.get("LP_BMD_FIRST","LogicPacks"),"lastname":os.environ.get("LP_BMD_LAST","User"),"email":os.environ.get("LP_BMD_EMAIL","dev@example.com"),"phone":"","country":os.environ.get("LP_BMD_COUNTRY","us"),"street":"","state":os.environ.get("LP_BMD_STATE",""),"city":os.environ.get("LP_BMD_CITY",""),"product":"DaVinci Resolve"}))')
  url=$(curl -fsSL -A 'Mozilla/5.0' -H 'Content-Type: application/json;charset=UTF-8' -H 'Origin: https://www.blackmagicdesign.com' \
        -H "Referer: https://www.blackmagicdesign.com/support/download/$did/Linux" --data-raw "$body" \
        "https://www.blackmagicdesign.com/api/register/us/download/$did") || die "bmd register api refused (since 2026-12 it needs the browser form): download DaVinci_Resolve_<ver>_Linux.zip yourself and lp machine cp it to <id>:/work/resolve/, then rerun setup"
  case "$url" in https://*) ;; *) die "bmd did not return a download url: ${url:0:200}";; esac
  retry curl -fsSL -o /tmp/resolve.zip "$url" || die "resolve download"
  fi
  say "davinci: install Resolve $ver"
  w=$(mktemp -d /tmp/resolve.XXXX); cd $w && unzip -q /tmp/resolve.zip && rm -f /tmp/resolve.zip
  run=$(ls DaVinci_Resolve_*_Linux.run | head -1); chmod +x "$run"
  ./"$run" --appimage-extract >/dev/null 2>&1 || die "appimage extract"
  [ -f squashfs-root/docs/License.html ] && cp squashfs-root/docs/License.html /work/resolve/EULA.html
  chmod 755 $w; chmod -R a+rX $w/squashfs-root
  sudo -u editor env -u DISPLAY HOME=/home/editor SKIP_PACKAGE_CHECK=1 $w/squashfs-root/AppRun -i -y >>"$LP_LOG" 2>&1
  [ -x /opt/resolve/bin/resolve ] || die "Resolve installer did not produce /opt/resolve/bin/resolve (see $LP_LOG)"
  cd /; rm -rf $w
  mkdir -p /opt/resolve/libs/_disabled
  for f in /opt/resolve/libs/libglib-2.0.so* /opt/resolve/libs/libgio-2.0.so* /opt/resolve/libs/libgmodule-2.0.so* /opt/resolve/libs/libgobject-2.0.so*; do
    [ -e "$f" ] && mv "$f" /opt/resolve/libs/_disabled/
  done
  chown -R editor:editor /opt/resolve/logs /opt/resolve/configs /opt/resolve/Developer 2>/dev/null
  echo "$ver" > /opt/resolve/LP_VERSION
fi
d=/home/editor/.local/share/DaVinciResolve/Fusion/Scripts/Utility; mkdir -p $d
cp /opt/lp/image/lp_render.lua $d/ && chown -R editor:editor /home/editor/.local
install -m 755 /opt/lp/image/lp-resolve /opt/lp/bin/lp-resolve && ln -sf /opt/lp/bin/lp-resolve /usr/local/bin/lp-resolve
say "davinci: ready Resolve $(cat /opt/resolve/LP_VERSION 2>/dev/null)"
