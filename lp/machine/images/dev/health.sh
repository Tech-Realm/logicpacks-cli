#!/usr/bin/env bash
# outcome: a tiny TS project runs under node, bun and python; docker runs a container (where docker is allowed)
. /opt/lp/lib.sh
d=$(mktemp -d); cd $d
echo 'console.log("sum", [1,2,3].reduce((a,b)=>a+b))' > t.ts
b=$(bun t.ts) || die bun; [ "$b" = "sum 6" ] || die "bun said $b"
n=$(node -e 'console.log(6*7)'); [ "$n" = 42 ] || die node
p=$(python3 -c 'print(2**10)'); [ "$p" = 1024 ] || die python
git init -q r && git -C r -c user.email=a@b -c user.name=lp commit -q --allow-empty -m init || die git
gh --version >/dev/null || die gh
dk="skipped (no docker inside containers / rented boxes)"
if have docker; then
  systemctl start docker 2>/dev/null || (dockerd >/tmp/dockerd.log 2>&1 &) ; for i in $(seq 1 20); do docker info >/dev/null 2>&1 && break; sleep 1; done
  docker run --rm hello-world 2>&1 | grep -q "Hello from Docker" && dk=ok || die "docker run failed"
fi
echo "HEALTH OK dev node=$(node -v) bun=$(bun -v) python=$(python3 -V | cut -d' ' -f2) uv=$(uv --version | cut -d' ' -f2) docker=$dk"
