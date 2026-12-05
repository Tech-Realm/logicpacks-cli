#!/usr/bin/env bash
# outcome: the phone boots and Chrome opens a page (runs on the emulator host, inside the instance container)
set -o pipefail
A=${ADB:-adb -s emulator-5554}
for i in $(seq 1 90); do [ "$($A shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ] && break; sleep 3; done
[ "$($A shell getprop sys.boot_completed | tr -d '\r')" = 1 ] || { echo "LP_FAIL: not booted"; exit 1; }
rel=$($A shell getprop ro.build.version.release | tr -d '\r')
$A shell input keyevent 82 >/dev/null 2>&1
$A shell am start -a android.intent.action.VIEW -d "data:text/html,<title>lp-android-ok</title><h1 style=font-size:80px>lp android ok</h1>" com.android.chrome >/dev/null 2>&1 \
  || $A shell am start -a android.intent.action.VIEW -d "https://example.com" com.android.chrome >/dev/null
sleep 8
# dismiss Chrome first-run if it shows, then re-open
for k in 1 2 3; do
  if $A shell dumpsys window | grep -q 'FirstRunActivity\|ToSAndUMAFirstRunFragment'; then
    $A shell input keyevent 61 >/dev/null; $A shell input keyevent 66 >/dev/null; sleep 3
  fi
done
# a just-booted launcher can take the foreground back; wait up to ~60 s for Chrome, re-opening the page each round
for k in 1 2 3 4 5 6; do
  $A shell am start -a android.intent.action.VIEW -d "https://example.com" com.android.chrome >/dev/null; sleep 10
  focus=$($A shell dumpsys window | grep -m1 mCurrentFocus | tr -d '\r')
  echo "$focus" | grep -q 'com.android.chrome' && break
done
$A exec-out screencap -p > /tmp/lp-android.png 2>/dev/null; sz=$(wc -c < /tmp/lp-android.png)
echo "$focus" | grep -q 'com.android.chrome' || { echo "LP_FAIL: chrome not in front: $focus"; exit 1; }
echo "HEALTH OK android $rel chrome=$($A shell dumpsys package com.android.chrome | grep -m1 versionName | tr -d '\r ' ) focus=chrome screenshot=${sz}B"
