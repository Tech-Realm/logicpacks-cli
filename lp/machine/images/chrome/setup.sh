#!/usr/bin/env bash
. /opt/lp/lib.sh
say "chrome: packages"
apt_install ca-certificates curl gnupg fonts-liberation fonts-noto-color-emoji python3 python3-venv xz-utils procps sudo
ARCH=$(dpkg --print-architecture 2>/dev/null || uname -m)
if [ "$ARCH" = amd64 ] && ! have google-chrome; then
  curl -fsSL -o /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb || die "chrome download"
  retry apt-get install -y -qq /tmp/chrome.deb >>"$LP_LOG" 2>&1 || die "chrome install"; rm -f /tmp/chrome.deb
fi
hb; say "chrome: node + playwright"
node_install
[ "$ARCH" = amd64 ] && export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
mkdir -p /opt/lp/chrome && cd /opt/lp/chrome
[ -f package.json ] || echo '{"name":"lp-chrome","private":true,"type":"module"}' > package.json
npm i --silent --no-audit --no-fund playwright@1.49.1 >>"$LP_LOG" 2>&1 || die "npm playwright"
if [ "$ARCH" != amd64 ] && ! have google-chrome; then
  # Google ships no Linux arm64 Chrome: use Playwright's Chromium build (same CDP) as google-chrome
  export PLAYWRIGHT_BROWSERS_PATH=/opt/lp/browsers
  retry npx --yes playwright@1.49.1 install --with-deps chromium >>"$LP_LOG" 2>&1 || die "playwright chromium"
  c=$(ls -d /opt/lp/browsers/chromium-*/chrome-linux/chrome | head -1); [ -x "$c" ] || die "chromium not found"
  ln -sf "$c" /usr/local/bin/google-chrome; chmod -R a+rX /opt/lp/browsers
fi
python3 -m venv /opt/lp/venv && /opt/lp/venv/bin/pip -q install playwright==1.49.1 >>"$LP_LOG" 2>&1 || die "pip playwright"
# make Playwright what a plain `python3` / `node` sees (login shells, which lp machine exec uses)
cat > /etc/profile.d/lp-chrome.sh <<'PROF'
export PATH=/opt/lp/venv/bin:$PATH
export NODE_PATH=/opt/lp/chrome/node_modules${NODE_PATH:+:$NODE_PATH}
export PLAYWRIGHT_BROWSERS_PATH=/opt/lp/browsers
PROF
ln -sf /opt/lp/venv/bin/python /usr/local/bin/lp-python
id agent >/dev/null 2>&1 || useradd -m -s /bin/bash agent
cat > /opt/lp/chrome/shot.mjs <<'JS'
// usage: node shot.mjs <url> <out.png> [cdp=http://127.0.0.1:9222]
import { chromium } from '/opt/lp/chrome/node_modules/playwright/index.mjs';
const [url, out, cdp = 'http://127.0.0.1:9222'] = process.argv.slice(2);
const b = await chromium.connectOverCDP(cdp);
const ctx = b.contexts()[0] || await b.newContext();
const p = await ctx.newPage();
await p.setViewportSize({ width: 1280, height: 800 });
await p.goto(url, { waitUntil: 'load', timeout: 60000 });
await p.screenshot({ path: out });
console.log(JSON.stringify({ title: await p.title(), url: p.url(), out }));
await p.close(); await b.close();
JS
cat > /opt/lp/bin/lp-chrome <<'SH'
#!/usr/bin/env bash
# lp-chrome start|stop|status [--space NAME]: headless Chrome, CDP on 127.0.0.1:9222, profile /home/agent/.lp-chrome/<space>
SPACE=default; ACT=${1:-start}; shift || true
while [ $# -gt 0 ]; do case $1 in --space) SPACE=$2; shift 2;; *) shift;; esac; done
PROF=/home/agent/.lp-chrome/$SPACE; mkdir -p "$PROF"; chown -R agent:agent /home/agent/.lp-chrome
up() { curl -fs http://127.0.0.1:9222/json/version >/dev/null 2>&1; }
case $ACT in
  status) up && curl -s http://127.0.0.1:9222/json/version || { echo down; exit 1; } ;;
  stop) pkill -f 'remote-debugging-port=9222' ; echo stopped ;;
  start)
    up && { curl -s http://127.0.0.1:9222/json/version; exit 0; }
    ARGS="--headless=new --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --user-data-dir=$PROF --no-first-run --no-default-browser-check --disable-dev-shm-usage --window-size=1280,800"
    sudo -u agent -H bash -c "nohup google-chrome $ARGS about:blank >/tmp/lp-chrome.log 2>&1 &"
    for i in $(seq 1 20); do up && break; sleep 1; done
    if ! up; then  # no user namespaces for the sandbox (some containers): fall back to --no-sandbox
      pkill -f 'remote-debugging-port=9222'; sleep 1
      sudo -u agent -H bash -c "nohup google-chrome $ARGS --no-sandbox about:blank >/tmp/lp-chrome.log 2>&1 &"
      for i in $(seq 1 20); do up && break; sleep 1; done
      up && echo "note: sandbox unavailable here, running with --no-sandbox" >&2
    fi
    up && curl -s http://127.0.0.1:9222/json/version || { tail -20 /tmp/lp-chrome.log; exit 1; } ;;
esac
SH
chmod +x /opt/lp/bin/lp-chrome; ln -sf /opt/lp/bin/lp-chrome /usr/local/bin/lp-chrome
say "chrome: ready $(google-chrome --version)"
