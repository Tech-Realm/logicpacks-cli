#!/usr/bin/env bash
. /opt/lp/lib.sh
say "dev: packages"
apt_install ca-certificates curl git build-essential python3 python3-venv python3-pip unzip jq gnupg lsb-release xz-utils
node_install
hb
have bun || { curl -fsSL https://bun.sh/install | BUN_INSTALL=/opt/bun bash >>"$LP_LOG" 2>&1 && ln -sf /opt/bun/bin/bun /usr/local/bin/bun; } || die bun
have uv || { curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh >>"$LP_LOG" 2>&1; } || die uv
if ! have gh; then
  v=2.63.2; a=$(dpkg --print-architecture 2>/dev/null || echo amd64)
  curl -fsSL https://github.com/cli/cli/releases/download/v$v/gh_${v}_linux_${a}.tar.gz | tar -xz -C /opt && ln -sf /opt/gh_${v}_linux_${a}/bin/gh /usr/local/bin/gh || die gh
fi
hb
# docker inside the machine: not in containers (no nested engine without privileges) and not on rented boxes
if [ "${LP_PROVIDER:-}" != vast ] && [ -z "${LP_IN_CONTAINER:-}" ] && ! have docker; then
  curl -fsSL https://get.docker.com | sh >>"$LP_LOG" 2>&1 || die docker
  if [ "${LP_PROVIDER:-}" = homelab ]; then
    # runc >= 1.3.3 (containerd.io >= 1.7.28-2) cannot start containers in an unprivileged Proxmox LXC on PVE 8.2
    # ("open sysctl net.ipv4.ip_unprivileged_port_start ... permission denied"); keep AppArmor on and pin the last working set
    v=$(apt-cache madison docker-ce | awk '{print $3}' | grep '^5:28\.' | head -1)
    c=$(apt-cache madison containerd.io | awk '{print $3}' | grep '^1\.7\.28-1' | head -1)
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q --allow-downgrades docker-ce=$v docker-ce-cli=$v containerd.io=$c >>"$LP_LOG" 2>&1 || die "docker pin"
    apt-mark hold docker-ce docker-ce-cli containerd.io >/dev/null
    systemctl restart docker
  fi
fi
mkdir -p /work
say "dev: ready node $(node -v) bun $(bun -v) $(gh --version | head -1)"
