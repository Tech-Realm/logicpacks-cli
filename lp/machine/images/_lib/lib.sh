# shared helpers for lp machine image setup/health scripts (bash, Ubuntu 22.04/24.04 or Debian 12, root)
set -o pipefail
export DEBIAN_FRONTEND=noninteractive
export HOME=${HOME:-/root} PATH=/opt/lp/bin:${PATH:-/usr/bin:/bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
LP_LOG=${LP_LOG:-/var/log/lp-setup.log}
mkdir -p /run/lp /opt/lp/bin /var/log 2>/dev/null
say() { echo "[lp $(date -u +%H:%M:%S)] $*"; }
die() { echo "LP_FAIL: $*" >&2; tail -n 25 "$LP_LOG" >&2 2>/dev/null; exit 1; }
retry() { local n=0; until "$@"; do n=$((n+1)); [ $n -ge 4 ] && return 1; sleep $((n*5)); done; }
apt_install() {
  if [ ! -f /run/lp/apt-updated ]; then retry apt-get update -qq || die "apt-get update"; touch /run/lp/apt-updated; fi
  retry apt-get install -y -qq --no-install-recommends "$@" >>"$LP_LOG" 2>&1 || die "apt install $*"
}
have() { command -v "$1" >/dev/null 2>&1; }
hb() { touch /run/lp/heartbeat 2>/dev/null || true; }
node_install() {  # Node 22 from nodejs.org binaries (no third-party apt repo)
  have node && node -v | grep -q '^v2[2-9]' && return 0
  local v=v22.12.0 arch=x64; [ "$(uname -m)" = aarch64 ] && arch=arm64
  apt_install ca-certificates curl xz-utils
  retry curl -fsSL --retry 5 --retry-all-errors -o /tmp/node.tar.xz "https://nodejs.org/dist/$v/node-$v-linux-$arch.tar.xz" || die "node download"
  tar -xJf /tmp/node.tar.xz -C /opt && rm -f /tmp/node.tar.xz || die "node untar"
  ln -sf /opt/node-$v-linux-$arch/bin/{node,npm,npx} /usr/local/bin/
}
gpu_present() { have nvidia-smi && nvidia-smi -L 2>/dev/null | grep -q GPU; }
gpu_fix() {  # nvidia/cuda images register cuda-compat libs; they break cuInit on GeForce/workstation cards with an older host driver
  gpu_present || return 0
  local n; n=$(nvidia-smi --query-gpu=name --format=csv,noheader | head -1)
  if ! echo "$n" | grep -qE 'A100|H100|H200|H800|A800|L40|L4$|A10$|A10G|A30|A40|T4|V100|B200|GH200'; then
    if ls /etc/ld.so.conf.d/*compat* >/dev/null 2>&1; then mkdir -p /etc/ld.so.conf.d.disabled; mv /etc/ld.so.conf.d/*compat* /etc/ld.so.conf.d.disabled/; ldconfig; fi
  fi
}
gpu_fix

# A rented host can have broken routes/DNS for one site (seen 2026-12-04 on a DE 4090: huggingface.co resolved to a
# wrong IPv6 and timed out, DoH was reset). Try the site, then pin its IPv4 from DNS-over-HTTPS; non-zero if unreachable,
# so setup fails fast and the next machine goes to another host.
reach_host() {
  local h=$1 ip
  curl -fsS -m 15 -o /dev/null "https://$h/" 2>/dev/null && return 0
  curl -4 -fsS -m 15 -o /dev/null "https://$h/" 2>/dev/null && { echo 'precedence ::ffff:0:0/96  100' >> /etc/gai.conf; say "$h: IPv4 only on this host"; return 0; }
  for ip in $(curl -fsS -m 15 -H 'accept: application/dns-json' "https://cloudflare-dns.com/dns-query?name=$h&type=A" 2>/dev/null \
              | grep -o '"data":"[0-9.]*"' | cut -d'"' -f4); do
    sed -i "/[[:space:]]$h\$/d" /etc/hosts 2>/dev/null
    echo "$ip $h" >> /etc/hosts
    curl -fsS -m 15 -o /dev/null "https://$h/" 2>/dev/null && { say "pinned $h -> $ip (host DNS was broken)"; return 0; }
  done
  return 1
}
