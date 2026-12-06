#!/usr/bin/env bash
# outcome: the GPU is visible to the driver
. /opt/lp/lib.sh
g=$(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null | head -1) || die nvidia-smi
[ -n "$g" ] || die "no GPU visible"
echo "HEALTH OK gpu=$g"
