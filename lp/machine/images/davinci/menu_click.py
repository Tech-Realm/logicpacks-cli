#!/usr/bin/env python3
"""menu_click.py <menu> <item> [<subitem>]: open a Resolve menu-bar menu and click through it with xdotool.
Resolve draws its own Qt menus without accessibility, so positions are fixed for the 1920x1080 Xvfb screen
(measured live on Resolve 21.2 free, see /opt/lp/image/menu_coords.json). Override the file for other layouts."""
import json, os, subprocess, sys, time
coords = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "menu_coords.json")))
env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":99"))
def click(x, y, hover=False):
    subprocess.run(["xdotool", "mousemove", str(x), str(y)], env=env, check=True); time.sleep(0.6)
    if not hover:
        subprocess.run(["xdotool", "click", "1"], env=env, check=True); time.sleep(0.8)
path = sys.argv[1:]
for i, name in enumerate(path):
    key = "/".join(path[:i + 1])
    if key not in coords: sys.exit("menu_click: no coordinates for %r in menu_coords.json" % key)
    x, y = coords[key]
    click(x, y, hover=(0 < i < len(path) - 1))
print("clicked", " > ".join(path))
