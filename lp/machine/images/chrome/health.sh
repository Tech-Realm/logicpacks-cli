#!/usr/bin/env bash
# outcome: Chrome opens a page through CDP and screenshots it
. /opt/lp/lib.sh
lp-chrome start >/dev/null || die "chrome did not start"
cat > /tmp/lp-health.html <<'H'
<html><head><title>lp-health-ok</title></head><body style="background:#123;color:#fff;font:40px sans-serif">lp machine chrome health</body></html>
H
r=$(node /opt/lp/chrome/shot.mjs file:///tmp/lp-health.html /tmp/lp-health-chrome.png) || die "cdp screenshot failed"
echo "$r" | grep -q '"title":"lp-health-ok"' || die "unexpected page: $r"
sz=$(stat -c %s /tmp/lp-health-chrome.png); [ "$sz" -gt 2000 ] || die "screenshot too small ($sz bytes)"
net=$(node /opt/lp/chrome/shot.mjs https://example.com /tmp/lp-health-net.png 2>/dev/null | grep -o '"title":"[^"]*"' || echo '"title":"(no network)"')
v=$(curl -s http://127.0.0.1:9222/json/version | grep -o '"Browser": *"[^"]*"')
pw=$(bash -lc 'python3 -c "import playwright,sys;print(\"py\")" && node -e "require(\"playwright\");console.log(\"node\")"' 2>&1 | tr '\n' ' ')
echo "$pw" | grep -q "py node" || die "playwright not importable from a login shell: $pw"
echo "HEALTH OK chrome playwright=py+node $v screenshot=${sz}B example.com $net"
